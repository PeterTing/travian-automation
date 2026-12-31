"""Step 3 Sender: dedicated independent browser lane that ONLY presses Start all every 11 minutes.

Key invariants:
  - Runs on its own dedicated browser lane (never shares a queue or lock with ListOrganizer,
    DiscoveryScouter, Demolisher, or QuarantineHandler) -> 16-min gap from long farm_list
    passes is impossible by construction.
  - standby_active gate is REMOVED: Sender always presses Start all on schedule.
  - Never delegates, never edits troops, never opens or closes any row/list.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from travian.v2.rules import CYCLE_SECONDS
from travian.v2.write_gateway import WriteGateway, WriteResult


@dataclass
class SendEvent:
    timestamp: float
    ok: bool
    duration_s: float
    gap_since_prev_s: float | None = None
    reason: str = "ok"


@dataclass
class Sender:
    """Dedicated Step 3 Sender — presses Start all every 11 minutes and nothing else."""

    gateway: WriteGateway
    interval_seconds: float = CYCLE_SECONDS  # 660s (11 min)
    clock: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], float] = time.time
    history: list[SendEvent] = field(default_factory=list)
    _last_send_mono: float | None = field(default=None, init=False)
    _stop_event: threading.Event = field(default_factory=threading.Event, init=False)
    _thread: threading.Thread | None = field(default=None, init=False)

    def is_due(self, now_mono: float | None = None) -> bool:
        now = self.clock() if now_mono is None else now_mono
        if self._last_send_mono is None:
            return True
        return (now - self._last_send_mono) >= self.interval_seconds

    def press_once(self) -> SendEvent:
        """Execute a single Start all press via WriteGateway as role='Sender'."""
        t0 = self.clock()
        wall_t = self.wall_clock()
        gap = (t0 - self._last_send_mono) if self._last_send_mono is not None else None
        res: WriteResult = self.gateway.press_start_all("Sender")
        t1 = self.clock()
        self._last_send_mono = t0
        ev = SendEvent(
            timestamp=wall_t,
            ok=res.ok,
            duration_s=max(0.0, t1 - t0),
            gap_since_prev_s=gap,
            reason=res.reason,
        )
        self.history.append(ev)
        return ev

    def start_dedicated_lane(self, *, poll_sleep: float = 0.05) -> None:
        """Start Sender on its own dedicated thread so other jobs can never block Start all."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                if self.is_due():
                    self.press_once()
                self._stop_event.wait(poll_sleep)

        self._thread = threading.Thread(target=_loop, name="v2-sender-lane", daemon=True)
        self._thread.start()

    def stop_dedicated_lane(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    @property
    def max_gap_seconds(self) -> float:
        gaps = [e.gap_since_prev_s for e in self.history if e.gap_since_prev_s is not None]
        return max(gaps) if gaps else 0.0
