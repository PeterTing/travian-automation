"""Offline simulation of daily map discovery and dead-farm observation."""
from __future__ import annotations

import hashlib
import tempfile
from datetime import datetime, timedelta
from email.utils import formatdate
from pathlib import Path
from typing import Any

from travian.modules.map_schedule import DEFAULT_UPDATE_SECONDS, TAIPEI, MapSyncScheduler
from travian.v2.observation import ObservationTracker


def simulate_observation(
    reports: list[dict[str, Any]],
    *,
    start: float,
    end: float,
    tracker: ObservationTracker | None = None,
) -> dict[str, Any]:
    obs = tracker if tracker is not None else ObservationTracker()
    for rep in reports:
        at = float(rep["at"])
        xy = str(rep.get("xy") or "")
        if xy and not rep.get("is_oasis") and rep.get("kind") == "raid":
            if xy not in obs.entries:
                obs.admit_dead_farm(xy=xy, village_id=int(rep.get("source_vid") or 0), now=start)
            entry = obs.entries[xy]
            if not entry.classified:
                obs.record_raid(
                    xy=xy,
                    haul=float(rep.get("haul") or 0.0),
                    carry_cap=float(rep.get("carry") or 0.0),
                    troop_count=2,
                )
        obs.pop_ready_targets(at)
    obs.pop_ready_targets(end)
    return {
        "early_graduation_hours": (
            obs.early_graduation_seconds / 3600.0 if obs.early_graduation_seconds is not None else None
        ),
        "early_graduation_min_nonfull": obs.early_graduation_min_nonfull,
        "fallback_hours": obs.duration_seconds / 3600.0,
        "observed": len(obs.entries),
        "graduated": sum(1 for e in obs.entries.values() if e.classified),
    }


def simulate_map_discovery(
    *,
    days: int = 3,
    server_delay_minutes: float = 0.0,
    provide_last_modified: bool = True,
) -> dict[str, Any]:
    """Run the production scheduler against an entirely offline daily map server."""
    start = datetime(2027, 1, 1, 0, 0, tzinfo=TAIPEI)
    counts = {"head": 0, "get": 0}
    clock = {"now": start.timestamp()}
    results: list[dict[str, Any]] = []

    def publication() -> float | None:
        local = datetime.fromtimestamp(clock["now"], TAIPEI)
        midnight = datetime(local.year, local.month, local.day, tzinfo=TAIPEI)
        pub = midnight.timestamp() + DEFAULT_UPDATE_SECONDS + server_delay_minutes * 60.0
        if clock["now"] >= pub:
            return pub
        prev = midnight - timedelta(days=1)
        return prev.timestamp() + DEFAULT_UPDATE_SECONDS + server_delay_minutes * 60.0

    def head(_server: str) -> dict[str, str]:
        counts["head"] += 1
        pub = publication()
        if provide_last_modified and pub is not None:
            return {"last-modified": formatdate(pub, usegmt=True)}
        return {}

    def download(_server: str) -> tuple[str, str, dict[str, str]]:
        counts["get"] += 1
        pub = publication()
        text = f"simulated-map-{pub}"
        meta = {"last-modified": formatdate(pub, usegmt=True)} if provide_last_modified and pub is not None else {}
        return text, hashlib.sha256(text.encode()).hexdigest(), meta

    with tempfile.TemporaryDirectory(prefix="travian-map-sim-") as td:
        scheduler = MapSyncScheduler(None, "https://rog.x1.asia.travian.com", state_path=Path(td) / "state.json")
        for step in range(days * 24 * 2):
            clock["now"] = start.timestamp() + step * 1800.0
            res = scheduler.sync(clock["now"], head=head, download=download)
            if res["status"] != "skipped":
                results.append({
                    "at": datetime.fromtimestamp(clock["now"], TAIPEI).isoformat(),
                    "status": res["status"],
                })
        final = scheduler.state
    return {
        "days": days,
        "head_requests": counts["head"],
        "downloads": counts["get"],
        "checks": results,
        "updates": final.get("history", []),
    }
