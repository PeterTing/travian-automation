"""V2Patrol: monitors every rollback condition, holding-list invariant, and Start-all gap.

Rollback triggers (Peter 12:08):
  1. Start all not pressed / gap > CYCLE_SECONDS + grace_s (catches 16-min gap 11:45 -> 12:01)
  2. Any active oasis row not sent in the cycle
  3. Any active row left in ANY holding or quarantine list after the owner's pass
  4. Any refused write (including ownership violation or readback_mismatch)
  5. Any ASI or KOALA rule violation

Additional health checks:
  - Any attack<84.5 unit with count == 1
  - Any mixed active/inactive list
  - Duplicate scout within 24h cooldown
  - Clearing queue backlog (>25) or staleness (>2h)
"""
from __future__ import annotations

from dataclasses import dataclass, field

from travian.v2.models import SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    CYCLE_SECONDS,
    attack_floor,
    is_asi,
    is_holding_list_name,
    is_koala,
)
from travian.v2.sender import SendEvent


@dataclass
class PatrolFinding:
    code: str
    severity: str  # "rollback" | "error" | "warn"
    message: str


@dataclass
class PatrolReport:
    findings: list[PatrolFinding] = field(default_factory=list)

    @property
    def should_rollback(self) -> bool:
        return any(f.severity == "rollback" for f in self.findings)

    @property
    def errors(self) -> list[PatrolFinding]:
        return [f for f in self.findings if f.severity in ("rollback", "error")]


class V2Patrol:
    """Comprehensive v2 invariant & rollback auditor."""

    def __init__(
        self,
        *,
        start_all_grace_s: float = 60.0,
        max_clearing_backlog: int = 25,
        max_clearing_age_s: float = 7200.0,
    ) -> None:
        self.start_all_grace_s = start_all_grace_s
        self.max_clearing_backlog = max_clearing_backlog
        self.max_clearing_age_s = max_clearing_age_s

    def check(
        self,
        *,
        send_history: list[SendEvent],
        slots: list[SlotRecord],
        villages: dict[int, VillageState],
        targets: dict[str, TargetRecord],
        unsent_active_oasis_xys: list[str] | None = None,
        refused_writes: list[dict] | None = None,
        demolished_xys: list[str] | None = None,
        koala_held: dict[str, dict] | None = None,
        discovery_state_path: str | None = None,
        koala_raid_reports: list[dict] | None = None,
        duplicate_scout_xys: list[str] | None = None,
        clearing_queue_len: int = 0,
        oldest_clearing_age_s: float = 0.0,
    ) -> PatrolReport:
        rep = PatrolReport()

        # 1. Start all pressed & gap check
        if not send_history or not any(e.ok for e in send_history):
            rep.findings.append(
                PatrolFinding("start_all_not_pressed", "rollback", "Start all was never successfully pressed")
            )
        else:
            max_allowed = CYCLE_SECONDS + self.start_all_grace_s
            for ev in send_history:
                if not ev.ok:
                    rep.findings.append(
                        PatrolFinding("start_all_failed", "rollback", f"Start all failed: {ev.reason}")
                    )
                if ev.gap_since_prev_s is not None and ev.gap_since_prev_s > max_allowed:
                    rep.findings.append(
                        PatrolFinding(
                            "start_all_gap_exceeded",
                            "rollback",
                            f"Start all gap {ev.gap_since_prev_s:.1f}s > allowed {max_allowed:.1f}s",
                        )
                    )

        # 2. Active oasis rows not sent
        for xy in unsent_active_oasis_xys or []:
            rep.findings.append(
                PatrolFinding("unsent_active_oasis", "rollback", f"Active oasis row {xy} was not sent this cycle")
            )

        # 3. Active row in ANY holding / quarantine list + mixed lists + ASI + attack<84.5 floor
        by_list: dict[tuple[int, int, str], list[SlotRecord]] = {}
        for sl in slots:
            by_list.setdefault((sl.village_id, sl.list_id, sl.list_name), []).append(sl)
            tgt = targets.get(sl.xy)
            if sl.active and is_holding_list_name(sl.list_name):
                rep.findings.append(
                    PatrolFinding(
                        "active_row_in_holding_list",
                        "rollback",
                        f"Holding/quarantine list {sl.list_name!r} has active row {sl.xy}",
                    )
                )
            if sl.active and is_asi(tgt):
                rep.findings.append(
                    PatrolFinding("asi_violation", "rollback", f"Active slot raiding ASI target {sl.xy}")
                )
            if sl.active:
                v = villages.get(sl.village_id)
                tribe = v.tribe if v else 1
                for u, n in sl.troops.items():
                    if n > 0 and n < attack_floor(tribe, u):
                        rep.findings.append(
                            PatrolFinding(
                                "attack_floor_violation",
                                "error",
                                f"Active row {sl.xy} unit {u}={n} < floor {attack_floor(tribe, u)}",
                            )
                        )

        for (vid, lid, lname), lslots in by_list.items():
            if is_holding_list_name(lname):
                continue
            states = {s.active for s in lslots}
            if len(states) > 1:
                rep.findings.append(
                    PatrolFinding(
                        "mixed_active_inactive_list",
                        "error",
                        f"List #{lid} ({lname}) in village {vid} mixes active and inactive rows",
                    )
                )

        # 4. Refused writes
        for rw in refused_writes or []:
            rep.findings.append(
                PatrolFinding(
                    "refused_write",
                    "rollback",
                    f"Refused write role={rw.get('role')} action={rw.get('action')} reason={rw.get('reason')}",
                )
            )

        # 5. KOALA demolition check
        for xy in demolished_xys or []:
            if is_koala(targets.get(xy)):
                rep.findings.append(
                    PatrolFinding("koala_violation", "rollback", f"KOALA target {xy} was demolished")
                )

        # 6. Duplicate scouts within 24h
        for xy in duplicate_scout_xys or []:
            rep.findings.append(
                PatrolFinding("duplicate_scout_24h", "error", f"Duplicate scout dispatched for {xy} within 24h")
            )

        # 7. Clearing queue backlog / staleness
        if clearing_queue_len > self.max_clearing_backlog or oldest_clearing_age_s > self.max_clearing_age_s:
            rep.findings.append(
                PatrolFinding(
                    "clearing_queue_backlog",
                    "warn",
                    f"Clearing queue len={clearing_queue_len}, oldest={oldest_clearing_age_s/3600.0:.1f}h",
                )
            )

        # KOALA targets with wall/residence are held: not demolished, not listed. Report them.
        held_all = dict(koala_held or {})
        if discovery_state_path:
            try:
                import json
                from pathlib import Path

                sp = Path(discovery_state_path)
                if sp.exists():
                    held_all.update(json.loads(sp.read_text(encoding="utf-8")).get("koala_held") or {})
            except (OSError, ValueError):
                pass
        for xy, held in sorted(held_all.items()):
            rep.findings.append(
                PatrolFinding(
                    "koala_held_not_demolished",
                    "warn",
                    f"KOALA {xy} wall={held.get('wall')} residence={held.get('residence')} palace={held.get('palace')} held: not demolished, not added to farm lists; reason={held.get('reason', '')}",
                )
            )

        # Any loss on a KOALA target is an error.
        import json
        from pathlib import Path

        discovery_data: dict = {}
        if discovery_state_path:
            try:
                sp2 = Path(discovery_state_path)
                if sp2.exists():
                    discovery_data = json.loads(sp2.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                discovery_data = {}
        discovery_targets = discovery_data.get("targets") or {}

        def koala_xy(xy: str) -> bool:
            return bool(
                is_koala(targets.get(xy))
                or xy in held_all
                or (discovery_targets.get(xy) or {}).get("koala")
            )

        losses_found: list[str] = []
        for sl in slots:
            if not sl.is_oasis and sl.icon in (2, 3) and koala_xy(sl.xy):
                color = "yellow" if sl.icon == 2 else "red"
                losses_found.append(f"KOALA {sl.xy} in village {sl.village_id}: {color} sword")

        for ev in discovery_data.get("koala_losses") or []:
            losses_found.append(
                f"KOALA {ev.get('xy')} in village {ev.get('village_id')}: "
                f"{ev.get('kind')} ({ev.get('id')}) losses={ev.get('losses') or {}}"
            )

        for rr in koala_raid_reports or []:
            xy = str(rr.get("xy") or "")
            if not koala_xy(xy):
                continue
            losses = rr.get("losses") or 0
            lost = sum(int(n or 0) for n in losses.values()) if isinstance(losses, dict) else int(losses or 0)
            sword = str(rr.get("sword") or "green").lower()
            if lost > 0 or sword in ("red", "yellow"):
                losses_found.append(f"KOALA {xy}: raid {rr.get('id')} sword={sword} losses={lost}")

        for message in dict.fromkeys(losses_found):
            rep.findings.append(PatrolFinding("koala_troop_loss", "error", message))

        for sl in slots:
            info2 = discovery_targets.get(sl.xy) or {}
            k2 = info2.get("koala") or {}
            if not k2 or not sl.active or sl.is_oasis or int(info2.get("village_id") or 0) != int(sl.village_id):
                continue
            minimum = k2.get("minimum") or {}
            if info2.get("bucket") != "KOALA不死兵":
                rep.findings.append(PatrolFinding(
                    "koala_held_active", "error", f"Held KOALA target {sl.xy} is active"
                ))
            elif any(int((sl.troops or {}).get(u, 0) or 0) < int(n) for u, n in minimum.items()):
                rep.findings.append(PatrolFinding(
                    "koala_below_lossless_floor", "error",
                    f"KOALA {sl.xy} troops {sl.troops} below lossless minimum {minimum}",
                ))

        return rep
