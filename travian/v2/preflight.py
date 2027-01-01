"""Bounded check and correction of every open farm-list row before Start all."""
from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from travian.v2.models import SlotRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    classify_slot_is_oasis,
    clean_troops,
    enforce_attack_floor,
    is_canonical_oasis,
)

Key = tuple[int, int]


def _key(s: SlotRecord) -> Key:
    return (int(s.village_id), int(s.list_id))


def _group(slots: list[SlotRecord]) -> dict[Key, list[SlotRecord]]:
    out: dict[Key, list[SlotRecord]] = defaultdict(list)
    for s in slots:
        if s.village_id not in DISABLED_VILLAGES:
            out[_key(s)].append(replace(s, troops=clean_troops(s.troops)))
    return dict(out)


def _demand(rows: list[SlotRecord]) -> Counter:
    out: Counter = Counter()
    for s in rows:
        if s.active:
            out.update(clean_troops(s.troops))
    return out


def _efficiency(rows: list[SlotRecord], oasis_meta: dict) -> float:
    total = 0.0
    troops = 0
    for s in rows:
        if not s.active:
            continue
        n = sum(clean_troops(s.troops).values())
        haul = max(0, int(s.haul or 0))
        if classify_slot_is_oasis(s, oasis_meta):
            haul = max(haul, 40)
        total += haul / max(1.0, float(s.distance or 1.0))
        troops += n
    return total / max(1, troops)


def _owner(list_name: str, action: str):
    from travian.v2.write_gateway import ROLE_ALLOWED_ACTIONS, _role_owns_list

    for role in ("ListOrganizer", "DiscoveryScouter", "QuarantineHandler"):
        if action in ROLE_ALLOWED_ACTIONS[role] and _role_owns_list(role, list_name, action):
            return role
    return None


@dataclass
class PreflightReport:
    checked_rows: int = 0
    writes: int = 0
    corrected: list[dict[str, Any]] = field(default_factory=list)
    excluded_lists: dict[int, dict[str, Any]] = field(default_factory=dict)
    sendable_lists: int = 0

    @property
    def blocked(self) -> bool:
        return bool(self.excluded_lists) and self.sendable_lists == 0


@dataclass
class StartAllPreflight:
    gateway: Any
    max_writes: int = 40
    time_budget_s: float = 45.0
    clock: Callable[[], float] = time.monotonic
    oasis_meta: dict = field(default_factory=dict)
    last_report: PreflightReport | None = field(default=None, init=False)
    totals: Counter = field(default_factory=Counter, init=False)

    def _log(self, reason: str, rows: list[SlotRecord] | None = None, **details: Any) -> None:
        first = rows[0] if rows else None
        self.gateway.action_logger.log(
            phase="decision",
            role="ListOrganizer",
            action="preflight",
            result="ok",
            list_name=first.list_name if first else "",
            slot_id=first.slot_id if first else None,
            xy=first.xy if first else "",
            intent="preflight_start_all",
            reason=reason,
            readback=details,
        )

    def _scan(self, groups: dict[Key, list[SlotRecord]], villages: dict[int, VillageState]):
        close: dict[Key, str] = {}
        edits: dict[Key, list[tuple[SlotRecord, dict[str, int]]]] = defaultdict(list)
        for key, rows in groups.items():
            active = [s for s in rows if s.active]
            if not active:
                continue
            village = villages.get(key[0])
            if village is None:
                close[key] = f"preflight_unknown_village:{key[0]}"
                continue
            if len(active) != len(rows):
                close[key] = f"preflight_mixed_list:{rows[0].list_name}"
                continue
            for s in active:
                troops = clean_troops(s.troops)
                low = [u for u, n in troops.items() if n < attack_floor(village.tribe, u)]
                if classify_slot_is_oasis(s, self.oasis_meta):
                    if not is_canonical_oasis(troops, village.village_id, village.name, village.tribe):
                        close[key] = f"preflight_oasis_composition:{s.xy}:{troops}"
                        break
                elif not troops:
                    close[key] = f"preflight_empty_troops:{s.xy}"
                    break
                elif low:
                    fixed = enforce_attack_floor(village.tribe, troops)
                    if any(n > int(village.total_troops.get(u, 0) or 0) for u, n in fixed.items()):
                        close[key] = f"preflight_attack_floor_unaffordable:{s.xy}"
                        break
                    edits[key].append((s, fixed))
            if key in close:
                edits.pop(key, None)
        return close, dict(edits)

    def _shortage(self, groups, villages, removed: set[Key]) -> dict[Key, str]:
        result: dict[Key, str] = {}
        by_village: dict[int, list[Key]] = defaultdict(list)
        for key, rows in groups.items():
            if key not in removed and any(s.active for s in rows):
                by_village[key[0]].append(key)
        for vid, keys in by_village.items():
            village = villages.get(vid)
            if village is None:
                continue
            remaining = list(keys)
            # Same fallback as ceasefire recovery when the page has no home-troop data.
            available = village.home_troops if village.home_troops else village.total_troops
            while remaining:
                demand: Counter = Counter()
                for key in remaining:
                    demand.update(_demand(groups[key]))
                short = {
                    u: (n, int(available.get(u, 0) or 0))
                    for u, n in demand.items()
                    if n > int(available.get(u, 0) or 0)
                }
                if not short:
                    break
                candidates = [
                    key for key in remaining
                    if any(_demand(groups[key]).get(u, 0) > 0 for u in short)
                ]
                chosen = min(
                    candidates,
                    key=lambda k: (_efficiency(groups[k], self.oasis_meta), -k[1]),
                )
                detail = ",".join(f"{u}={n}>{avail}" for u, (n, avail) in sorted(short.items()))
                result[chosen] = f"preflight_troop_shortage:{detail}"
                remaining.remove(chosen)
        return result

    def _has_budget(self, report: PreflightReport, start: float) -> bool:
        return report.writes < self.max_writes and (self.clock() - start) < self.time_budget_s

    def _write(self, report: PreflightReport, fn: Callable[[], Any], **kwargs) -> bool:
        from travian.v2.write_gateway import OwnershipViolationError, RuleViolationError

        report.writes += 1
        try:
            return bool(fn(**kwargs).ok)
        except (OwnershipViolationError, RuleViolationError):
            return False

    def _exclude(self, report: PreflightReport, key: Key, rows: list[SlotRecord], reason: str) -> None:
        report.excluded_lists[int(key[1])] = {
            "village_id": key[0],
            "list_id": key[1],
            "list_name": rows[0].list_name,
            "reason": reason,
            "rows": [s.xy for s in rows if s.active],
        }
        self._log(
            f"preflight_deferred_next_cycle:{reason}",
            rows,
            village_id=key[0],
            list_id=key[1],
            action="exclude_this_cycle",
        )

    def run(self) -> PreflightReport:
        page = self.gateway.page
        slots = page.fetch_live_farm_lists(refresh=True)
        villages = page.fetch_live_villages()
        start = self.clock()
        groups = _group(slots)
        report = PreflightReport(checked_rows=sum(1 for rows in groups.values() for s in rows if s.active))

        close, edits = self._scan(groups, villages)
        planned = {key: [replace(s, troops=dict(s.troops)) for s in rows] for key, rows in groups.items()}
        for key, changes in edits.items():
            for idx, s in enumerate(groups[key]):
                for changed, fixed in changes:
                    if changed is s:
                        planned[key][idx].troops = dict(fixed)

        close.update(self._shortage(planned, villages, set(close)))

        for key, reason in close.items():
            rows = groups[key]
            village = villages.get(key[0])
            self._log(reason, rows, village_id=key[0], list_id=key[1], action="close_list")
            ok = village is not None
            role = _owner(rows[0].list_name, "set_slot_active")
            if role is None:
                ok = False
            deferred = ""
            for s in rows:
                if not s.active:
                    continue
                if not ok:
                    break
                if not self._has_budget(report, start):
                    deferred = "write_budget_exhausted"
                    break
                ok = self._write(
                    report,
                    self.gateway.set_slot_active,
                    role=role,
                    list_name=s.list_name,
                    xy=s.xy,
                    active=False,
                    village=village,
                    reason=reason,
                )
                if ok:
                    s.active = False
                    report.corrected.append({
                        "action": "close", "village_id": key[0], "list_id": key[1],
                        "xy": s.xy, "reason": reason,
                    })
            if any(s.active for s in rows):
                why = deferred or ("write_failed" if role is not None and village is not None else "cannot_write")
                self._exclude(report, key, rows, f"{why}:{reason}")

        for key, changes in edits.items():
            if key in close:
                continue
            rows = groups[key]
            village = villages[key[0]]
            list_name = rows[0].list_name
            role = _owner(list_name, "edit_slot_troops")
            for s, fixed in changes:
                if not self._has_budget(report, start):
                    self._exclude(report, key, rows, f"write_budget_exhausted:attack_floor:{s.xy}")
                    break
                reason = f"preflight_raise_attack_floor:{s.xy}"
                ok = False
                if role is not None:
                    ok = self._write(
                        report,
                        self.gateway.edit_slot_troops,
                        role=role,
                        list_name=list_name,
                        xy=s.xy,
                        troops=fixed,
                        village=village,
                        reason=reason,
                    )
                if not ok:
                    # The remaining writes stay within the same budget; the list is not sent
                    # this cycle if raising the troop count did not succeed.
                    self._exclude(report, key, rows, f"write_failed:attack_floor:{s.xy}")
                    break
                s.troops = dict(fixed)
                report.corrected.append({
                    "action": "raise_to_floor", "village_id": key[0], "list_id": key[1],
                    "xy": s.xy, "reason": reason,
                })

        if report.writes:
            groups = _group(page.fetch_live_farm_lists(refresh=True))
            final_close, final_edits = self._scan(groups, villages)
            for key, reason in final_close.items():
                if key[1] not in report.excluded_lists:
                    self._exclude(report, key, groups[key], f"final_check:{reason}")
            for key in final_edits:
                if key[1] not in report.excluded_lists:
                    self._exclude(report, key, groups[key], "final_check:attack_floor")
            excluded = {k for k in groups if k[1] in report.excluded_lists}
            for key, reason in self._shortage(groups, villages, excluded).items():
                self._exclude(report, key, groups[key], f"final_check:{reason}")

        report.sendable_lists = sum(
            1 for key, rows in groups.items()
            if key[1] not in report.excluded_lists and any(s.active for s in rows)
        )
        self.totals["runs"] += 1
        self.totals["writes"] += report.writes
        self.totals["excluded_lists"] += len(report.excluded_lists)
        self.totals["blocked"] += int(report.blocked)
        self.last_report = report
        if report.writes or report.excluded_lists:
            self._log(
                "preflight_complete",
                checked_rows=report.checked_rows,
                writes=report.writes,
                excluded_lists=sorted(report.excluded_lists),
            )
        return report


SEND_ROUTE = "**/api/v1/farm-list/send**"


@contextmanager
def exclude_live_send_lists(page: Any, excluded: set[int]):
    """Let native Start all send safe lists while suppressing unresolved lists for one press."""
    excluded_ids = {str(int(x)) for x in excluded}
    stats: dict[str, Any] = {"suppressed": [], "unknown": 0}

    def suppress(route, ids: list[Any]) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"lists": [{"id": i, "targets": []} for i in ids]}),
        )

    def handle(route) -> None:
        request = route.request
        if str(getattr(request, "method", "")).upper() == "GET":
            route.fallback()
            return
        try:
            body = json.loads(request.post_data or "")
            lists = body.get("lists") if isinstance(body, dict) else None
            known = (
                isinstance(body, dict)
                and body.get("action") == "farmList"
                and set(body).issubset({"action", "lists"})
                and isinstance(lists, list)
                and len(lists) > 0
                and all(isinstance(item, dict) and set(item) == {"id"} for item in lists)
            )
        except (TypeError, ValueError):
            known = False
        if not known:
            stats["unknown"] += 1
            suppress(route, [])
            return
        kept = [item for item in lists if str(item["id"]) not in excluded_ids]
        dropped = [item for item in lists if str(item["id"]) in excluded_ids]
        if not dropped:
            route.fallback()
            return
        stats["suppressed"].extend(str(item["id"]) for item in dropped)
        if kept:
            route.continue_(post_data=json.dumps({**body, "lists": kept}, separators=(",", ":")))
        else:
            suppress(route, [item["id"] for item in dropped])

    page.route(SEND_ROUTE, handle)
    try:
        yield stats
    finally:
        page.unroute(SEND_ROUTE, handle)
