"""Pluggable simulation subsystems for current and future Travian bot features.

Every subsystem implements SimSubsystem.tick(world, dt_s) and exposes clean state/action
methods so both existing repo modules (build, training, adventures, celebration, tasks,
telegram) and future modules (market, defense alerts, expansion, alliance diplomacy)
can plug directly into TravianSimWorld without rewriting core world logic.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any


class SimSubsystem(ABC):
    name: str = "base"

    @abstractmethod
    def tick(self, world: Any, dt_s: float) -> None:
        """Advance subsystem state by dt_s simulated seconds."""


@dataclass
class BuildOrder:
    village_id: int
    building: str
    target_level: int
    completes_at: float


class ConstructionSubsystem(SimSubsystem):
    """Covers automations/build.py & modules/buildings.py (building queue & levels)."""
    name = "construction"

    def __init__(self) -> None:
        self.queue: list[BuildOrder] = []
        self.completed: list[BuildOrder] = []
        self.levels: dict[tuple[int, str], int] = {}

    def enqueue(self, village_id: int, building: str, target_level: int, duration_s: float, now: float) -> BuildOrder:
        order = BuildOrder(village_id, building, target_level, now + duration_s)
        self.queue.append(order)
        return order

    def tick(self, world: Any, dt_s: float) -> None:
        still: list[BuildOrder] = []
        for o in self.queue:
            if world.now >= o.completes_at:
                self.levels[(o.village_id, o.building)] = o.target_level
                self.completed.append(o)
            else:
                still.append(o)
        self.queue = still


@dataclass
class TrainOrder:
    village_id: int
    unit: str
    count: int
    completes_at: float


class TrainingSubsystem(SimSubsystem):
    """Covers modules/training.py (barracks/stable troop training)."""
    name = "training"

    def __init__(self) -> None:
        self.queue: list[TrainOrder] = []
        self.trained_total: dict[tuple[int, str], int] = {}

    def enqueue(self, village_id: int, unit: str, count: int, duration_s: float, now: float) -> TrainOrder:
        order = TrainOrder(village_id, unit, int(count), now + duration_s)
        self.queue.append(order)
        return order

    def tick(self, world: Any, dt_s: float) -> None:
        still: list[TrainOrder] = []
        for o in self.queue:
            if world.now >= o.completes_at:
                v = world.villages.get(o.village_id)
                if v is not None:
                    v.home_troops[o.unit] = v.home_troops.get(o.unit, 0) + o.count
                    v.total_troops[o.unit] = v.total_troops.get(o.unit, 0) + o.count
                key = (o.village_id, o.unit)
                self.trained_total[key] = self.trained_total.get(key, 0) + o.count
            else:
                still.append(o)
        self.queue = still


class HeroAdventureSubsystem(SimSubsystem):
    """Covers automations/adventure.py & modules/adventures.py."""
    name = "hero_adventure"

    def __init__(self) -> None:
        self.hero_hp: int = 100
        self.in_adventure_until: float = 0.0
        self.completed_adventures: int = 0
        self.available_adventures: int = 2

    def start_adventure(self, now: float, duration_s: float = 1800.0) -> bool:
        if self.available_adventures <= 0 or now < self.in_adventure_until or self.hero_hp < 20:
            return False
        self.available_adventures -= 1
        self.in_adventure_until = now + duration_s
        return True

    def tick(self, world: Any, dt_s: float) -> None:
        if self.in_adventure_until > 0 and world.now >= self.in_adventure_until:
            self.in_adventure_until = 0.0
            self.completed_adventures += 1
            self.hero_hp = max(10, self.hero_hp - 12)


class CelebrationSubsystem(SimSubsystem):
    """Covers modules/celebration.py (Town Hall small/great celebrations)."""
    name = "celebration"

    def __init__(self) -> None:
        self.active_until: dict[int, float] = {}
        self.completed_count: int = 0
        self.culture_points_gained: int = 0

    def start_celebration(self, village_id: int, now: float, duration_s: float = 86400.0, cp: int = 500) -> bool:
        if now < self.active_until.get(village_id, 0.0):
            return False
        self.active_until[village_id] = now + duration_s
        self.culture_points_gained += cp
        return True

    def tick(self, world: Any, dt_s: float) -> None:
        for vid, until in list(self.active_until.items()):
            if until > 0 and world.now >= until:
                self.active_until[vid] = 0.0
                self.completed_count += 1


class TasksSubsystem(SimSubsystem):
    """Covers automations/tasks.py & modules/tasks.py (daily quests/tasks)."""
    name = "tasks"

    def __init__(self) -> None:
        self.claimable_rewards: list[dict[str, Any]] = [{"id": "daily-1", "resources": 500}]
        self.claimed: list[dict[str, Any]] = []

    def claim_all(self) -> int:
        n = len(self.claimable_rewards)
        self.claimed.extend(self.claimable_rewards)
        self.claimable_rewards.clear()
        return n

    def tick(self, world: Any, dt_s: float) -> None:
        pass


class MarketSubsystem(SimSubsystem):
    """Future extension point: resource balancing & merchant transfers."""
    name = "market"

    def __init__(self) -> None:
        self.transfers: list[dict[str, Any]] = []

    def send_resources(self, src_vid: int, dst_vid: int, resources: dict[str, int], arrive_at: float) -> None:
        self.transfers.append({"src": src_vid, "dst": dst_vid, "resources": dict(resources), "arrive_at": arrive_at, "delivered": False})

    def tick(self, world: Any, dt_s: float) -> None:
        for tr in self.transfers:
            if not tr["delivered"] and world.now >= tr["arrive_at"]:
                tr["delivered"] = True


class DefenseAlertSubsystem(SimSubsystem):
    """Future extension point: incoming attack detection & defensive alerts."""
    name = "defense_alerts"

    def __init__(self) -> None:
        self.incoming_attacks: list[dict[str, Any]] = []
        self.alerts_emitted: list[dict[str, Any]] = []

    def register_incoming(self, target_vid: int, attacker_xy: str, arrives_at: float) -> None:
        ev = {"target_vid": target_vid, "attacker_xy": attacker_xy, "arrives_at": arrives_at, "alerted": False}
        self.incoming_attacks.append(ev)

    def tick(self, world: Any, dt_s: float) -> None:
        for ev in self.incoming_attacks:
            if not ev["alerted"]:
                ev["alerted"] = True
                self.alerts_emitted.append(dict(ev))


class ExpansionSubsystem(SimSubsystem):
    """Future extension point: settlers, chiefs, and village conquest/founding."""
    name = "expansion"

    def __init__(self) -> None:
        self.missions: list[dict[str, Any]] = []

    def tick(self, world: Any, dt_s: float) -> None:
        pass


class AllianceSubsystem(SimSubsystem):
    """Future extension point: alliance diplomacy & NAP/ally standing rules (ASI/KOALA)."""
    name = "alliance"

    def __init__(self) -> None:
        self.allies: set[int] = {19}      # ASI (never raid)
        self.no_catapult: set[str] = {"KOALA"}

    def tick(self, world: Any, dt_s: float) -> None:
        pass


class NotificationSubsystem(SimSubsystem):
    """Covers modules/telegram.py (in-memory notification sink for testing)."""
    name = "notifications"

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def emit(self, channel: str, text: str, now: float = 0.0) -> None:
        self.messages.append({"channel": channel, "text": text, "at": now})

    def tick(self, world: Any, dt_s: float) -> None:
        pass
