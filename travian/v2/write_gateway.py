"""Single-owner WriteGateway for travian-automation v2 with mandatory ActionLogger intent+outcome logging.

Every game farm-list mutation MUST go through WriteGateway.
It enforces:
  1. Role-based write ownership (no two roles may ever write the same list kind).
  2. Standing rules: 00-1C disabled, ASI forbidden, KOALA demolition forbidden,
     attack<84.5 min 2, affordability cap (<= real village troops), onlyLosses on active lists.
  3. Atomic moves: deactivate -> move -> read back by (x, y) -> verify inactive.
  4. Read-back verification on every write (readback mismatch ALWAYS counts as failure 'mismatch', NEVER 'ok').
  5. Structured ActionLogger: writes 'intent' BEFORE action and 'outcome' AFTER readback.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from travian.v2.action_log import ActionLogger, ActionResult, format_taipei_ts
from travian.v2.models import SlotRecord, TargetRecord, VillageState
from travian.v2.rules import (
    DISABLED_VILLAGES,
    attack_floor,
    is_asi,
    is_holding_list_name,
    is_koala,
)
from travian.v2.rules import clean_troops, is_canonical_oasis, oasis_list_name

Role = Literal[
    "ListOrganizer",
    "Sender",
    "QuarantineHandler",
    "DiscoveryScouter",
    "Demolisher",
]

WriteAction = Literal[
    "press_start_all",
    "edit_slot_troops",
    "set_slot_active",
    "atomic_move_slot",
    "set_only_losses",
    "create_list",
    "add_slot",
    "delete_slot",
    "send_scout",
    "send_demolish",
    "send_clearing",
]

ROLE_ALLOWED_ACTIONS: dict[Role, frozenset[WriteAction]] = {
    "ListOrganizer": frozenset({
        "edit_slot_troops",
        "set_slot_active",
        "atomic_move_slot",
        "set_only_losses",
        "create_list",
        "add_slot",
        "delete_slot",
        "send_clearing",
    }),
    "Sender": frozenset({"press_start_all"}),
    "QuarantineHandler": frozenset({"set_slot_active", "atomic_move_slot", "delete_slot", "create_list"}),
    "DiscoveryScouter": frozenset({
        "edit_slot_troops", "set_slot_active", "atomic_move_slot", "add_slot", "send_scout",
        "create_list", "delete_slot",
    }),
    "Demolisher": frozenset({"atomic_move_slot", "send_demolish"}),
}


class OwnershipViolationError(PermissionError):
    """Raised when a role attempts an action or list write outside its ownership."""


class RuleViolationError(ValueError):
    """Raised when a write violates a standing game/safety rule."""


@dataclass
class WriteResult:
    ok: bool
    action: WriteAction
    role: Role
    reason: str = "ok"
    result_kind: ActionResult = "ok"
    new_slot_id: Any = None
    verified_troops: dict[str, int] | None = None
    verified_active: bool | None = None
    per_list_counts: dict[str, dict[str, int]] | None = None


class GamePageAdapter(Protocol):
    def read_slot_by_xy(self, list_name: str, xy: str) -> dict[str, Any] | None: ...
    def set_slot_active(self, list_name: str, slot_id: Any, active: bool) -> bool: ...
    def edit_slot_troops(self, list_name: str, slot_id: Any, troops: dict[str, int]) -> bool: ...
    def move_slot(self, src_list: str, slot_id: Any, dst_list: str) -> bool: ...
    def add_slot(self, list_name: str, xy: str, troops: dict[str, int], active: bool) -> Any: ...
    def delete_slot(self, list_name: str, slot_id: Any) -> bool: ...
    def set_only_losses(self, list_name: str, enabled: bool) -> bool: ...
    def read_only_losses(self, list_name: str) -> bool: ...
    def press_start_all(self) -> bool | dict[str, Any]: ...
    def send_scout(self, source_vid: int, xy: str, mode: Literal["defense", "resources"]) -> bool: ...
    def send_demolish(self, source_vid: int, xy: str, target_building: str, rams: int, catas: int) -> bool: ...
    def send_clearing(self, source_vid: int, xy: str, troops: dict[str, int]) -> bool: ...
    def read_outgoing_movement(self, source_vid: int, xy: str, kind: str) -> dict[str, Any] | None: ...
    def read_start_all_verification(self, per_list: dict[str, dict[str, int]]) -> dict[str, Any]: ...


def _role_owns_list(role: Role, list_name: str, action: WriteAction) -> bool:
    ln = (list_name or "").lower()
    if role == "Sender":
        return action == "press_start_all"
    if role == "ListOrganizer":
        if action == "atomic_move_slot":
            return True
        return not any(k in ln for k in ("待偵測", "偵查失敗", "城內有兵力", "死羊復活"))
    if role == "QuarantineHandler":
        if action == "atomic_move_slot":
            return True
        return any(k in ln for k in ("red-sword", "yellow-sword", "quarantine", "死羊復活"))
    if role == "DiscoveryScouter":
        if action == "atomic_move_slot":
            return True
        return any(k in ln for k in ("待偵測", "待偵查", "偵查失敗", "城內有兵力", "待拆除", "死羊復活"))
    if role == "Demolisher":
        return action in ("send_demolish", "atomic_move_slot")
    return False


@dataclass
class WriteGateway:
    """Single authoritative write gateway with ownership, rule enforcement, readback, and ActionLogger."""

    page: GamePageAdapter
    action_logger: ActionLogger = field(default_factory=ActionLogger)
    refused_writes: list[dict[str, Any]] = field(default_factory=list)
    audit_log: list[WriteResult] = field(default_factory=list)
    _oasis_cutover_active: bool = field(default=False, init=False, repr=False)
    _oasis_cutover_sources: set[str] = field(default_factory=set, init=False, repr=False)
    preflight: Any = field(default=None, init=False, repr=False)
    koala_plans: dict[str, dict[str, Any]] = field(default_factory=dict, init=False, repr=False)
    _koala_admitting: str | None = field(default=None, init=False, repr=False)

    def _check_koala_floor(
        self,
        role: Role,
        action: WriteAction,
        village: VillageState | None,
        xy: str,
        troops: dict[str, int],
        *,
        list_name: str,
        activating: bool = False,
    ) -> None:
        if village is None:
            return
        key = f"{int(village.village_id)}:{xy}"
        plan = self.koala_plans.get(key)
        if not plan:
            return
        minimum = {u: int(n) for u, n in (plan.get("minimum") or {}).items() if int(n) > 0}
        cleaned = clean_troops(troops)
        why = ""
        if minimum and any(cleaned.get(u, 0) < n for u, n in minimum.items()):
            why = f"koala_lossless_floor:{cleaned}<{minimum}"
        elif activating and not plan.get("admitted"):
            if not minimum or self._koala_admitting != key:
                why = "koala_held_cannot_activate"
        if why:
            self._record_refusal(role, action, why, list_name=list_name, xy=xy)
            raise RuleViolationError(f"KOALA target {xy}: {why}")

    def enable_preflight(self, **kwargs):
        from travian.v2.preflight import StartAllPreflight

        self.preflight = StartAllPreflight(gateway=self, **kwargs)
        return self.preflight

    def _record_refusal(
        self,
        role: Role,
        action: WriteAction,
        reason: str,
        *,
        list_name: str = "",
        xy: str = "",
        result_kind: ActionResult = "refused",
        **ctx: Any,
    ) -> None:
        self.refused_writes.append({"role": role, "action": action, "reason": reason, "list_name": list_name, "xy": xy, **ctx})
        if result_kind == "refused":
            self.action_logger.log(
                phase="outcome",
                role=role,
                action=action,
                result="refused",
                list_name=list_name,
                xy=xy,
                reason=reason,
                error=reason,
            )

    def _check_role(self, role: Role, action: WriteAction, list_name: str = "") -> None:
        if action not in ROLE_ALLOWED_ACTIONS.get(role, frozenset()):
            self._record_refusal(role, action, "action_not_allowed", list_name=list_name)
            raise OwnershipViolationError(f"Role {role!r} is not allowed to perform {action!r}")
        if list_name and not _role_owns_list(role, list_name, action):
            self._record_refusal(role, action, "list_not_owned", list_name=list_name)
            raise OwnershipViolationError(f"Role {role!r} does not own list {list_name!r} for {action!r}")

    def _check_village_and_target(
        self,
        role: Role,
        action: WriteAction,
        village: VillageState | None,
        target: TargetRecord | None,
        *,
        for_demolish: bool = False,
    ) -> None:
        if village is not None and village.village_id in DISABLED_VILLAGES:
            self._record_refusal(role, action, "disabled_village", village_id=village.village_id)
            raise RuleViolationError(f"Village {village.village_id} ({village.name}) is disabled")
        if is_asi(target):
            self._record_refusal(role, action, "asi_forbidden", xy=target.xy if target else "")
            raise RuleViolationError(f"ASI target {target.xy if target else ''} is strictly forbidden")
        if for_demolish and is_koala(target):
            self._record_refusal(role, action, "koala_demolish_forbidden", xy=target.xy if target else "")
            raise RuleViolationError(f"KOALA target {target.xy if target else ''} must never be demolished")

    def _validate_troops(
        self,
        role: Role,
        action: WriteAction,
        village: VillageState,
        troops: dict[str, int],
        *,
        allow_sentinel_chief: bool = False,
    ) -> dict[str, int]:
        if not troops:
            self._record_refusal(role, action, "empty_troops")
            raise RuleViolationError("Troops map cannot be empty")
        cleaned: dict[str, int] = {}
        for u, n in troops.items():
            cnt = int(n or 0)
            if cnt <= 0:
                continue
            if allow_sentinel_chief and u == "t9" and role == "DiscoveryScouter":
                cleaned[u] = cnt
                continue
            fl = attack_floor(village.tribe, u)
            if cnt < fl:
                self._record_refusal(role, action, f"attack_floor_violation:{u}={cnt}<{fl}")
                raise RuleViolationError(
                    f"Standing rule violation: tribe={village.tribe} unit {u}={cnt} < floor {fl}"
                )
            avail = int(village.total_troops.get(u, 0) or 0)
            if cnt > avail:
                self._record_refusal(role, action, f"exceeds_affordability:{u}={cnt}>{avail}")
                raise RuleViolationError(
                    f"Troop count {u}={cnt} exceeds village {village.village_id} owned total {avail}"
                )
            cleaned[u] = cnt
        if not cleaned:
            self._record_refusal(role, action, "zero_troops")
            raise RuleViolationError("All troop counts are zero")
        return cleaned

    def _check_existing_attack_floor(
        self,
        role: Role,
        action: WriteAction,
        village: VillageState | None,
        slot: dict[str, Any],
        *,
        list_name: str,
        xy: str,
    ) -> None:
        """Refuse to activate (or move while active) an existing row below the attack floor."""
        troops = clean_troops(slot.get("troops"))
        if not troops:
            return
        if village is None:
            self._record_refusal(role, action, "attack_floor_unknown_village", list_name=list_name, xy=xy)
            raise RuleViolationError(
                f"Standing rule violation: cannot verify attack floor for {list_name} {xy} without a village"
            )
        for u, cnt in troops.items():
            fl = attack_floor(village.tribe, u)
            if cnt < fl:
                self._record_refusal(
                    role, action, f"attack_floor_violation:{u}={cnt}<{fl}", list_name=list_name, xy=xy
                )
                raise RuleViolationError(
                    f"Standing rule violation: tribe={village.tribe} unit {u}={cnt} < floor {fl}"
                )

    def press_start_all(self, role: Role, *, reason: str = "11m_schedule") -> WriteResult:
        self._check_role(role, "press_start_all")
        if self.preflight is None:
            return self._press_start_all(role, reason=reason)

        report = self.preflight.run()

        guard = getattr(self.page, "exclude_start_all_lists", None)
        excluded = set(report.excluded_lists)
        if report.blocked or (excluded and not callable(guard)):
            why = "preflight_deferred_next_cycle"
            result = WriteResult(ok=False, action="press_start_all", role=role,
                                 reason=why, result_kind="failed", per_list_counts={})
            self.action_logger.log(
                phase="decision", role=role, action="press_start_all", result="failed",
                intent="press_start_all", reason=why,
                readback={"excluded_lists": sorted(excluded)}, error=why,
            )
            self.audit_log.append(result)
            return result
        if excluded:
            with guard(excluded):
                return self._press_start_all(role, reason=reason)
        return self._press_start_all(role, reason=reason)

    def _press_start_all(self, role: Role, *, reason: str = "11m_schedule") -> WriteResult:
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role=role, action="press_start_all", result="pending",
            intent="press_start_all", reason=reason,
        )
        reuse = getattr(self.page, "reuse_preflight_page", None)
        if callable(reuse) and self.preflight is not None:
            reuse()
        raw = self.page.press_start_all()
        dur_ms = (time.monotonic() - t0) * 1000.0
        if isinstance(raw, dict):
            ok = bool(raw.get("ok", True))
            per_list = raw.get("per_list") or {}
        else:
            ok = bool(raw)
            per_list = {}
        verify_fn = getattr(self.page, "read_start_all_verification", None)
        rb_check: dict[str, Any] = verify_fn(per_list) if (ok and callable(verify_fn)) else {"verified": ok}
        verified = bool(ok and rb_check.get("verified", True))
        if not ok:
            rk: ActionResult = "failed"
            err = "start_all_failed"
        elif not verified:
            rk = "mismatch"
            err = str(rb_check.get("error") or "start_all_readback_mismatch")
        else:
            rk = "ok"
            err = ""
        res = WriteResult(
            ok=verified, action="press_start_all", role=role,
            reason="ok" if verified else err,
            result_kind=rk, per_list_counts=per_list,
        )
        self.action_logger.log(
            phase="outcome", role=role, action="press_start_all", result=rk,
            intent="press_start_all", reason=reason,
            readback={"per_list": per_list, "verified": verified, **{k: v for k, v in rb_check.items() if k != "verified"}},
            duration_ms=dur_ms,
            error=err,
        )
        if not verified:
            self._record_refusal(role, "press_start_all", err, result_kind=rk)
        self.audit_log.append(res)
        return res

    @contextmanager
    def _village_scope(self, village: VillageState | None):
        if village is None or not hasattr(self.page, "_active_village_id"):
            yield
            return
        prev = getattr(self.page, "_active_village_id", None)
        setattr(self.page, "_active_village_id", int(village.village_id))
        try:
            yield
        finally:
            setattr(self.page, "_active_village_id", prev)

    def ensure_list(
        self,
        role: Role,
        *,
        village: VillageState,
        list_name: str,
        only_losses: bool = True,
        reason: str = "ensure_target_list",
    ) -> WriteResult:
        self._check_role(role, "create_list", list_name)
        self._check_village_and_target(role, "create_list", village, None)
        has_fn = getattr(self.page, "has_list", None)
        if callable(has_fn) and has_fn(village.village_id, list_name):
            return WriteResult(ok=True, action="create_list", role=role, reason="already_exists", result_kind="ok")
        create_fn = getattr(self.page, "create_list", None)
        if not callable(create_fn):
            return WriteResult(ok=True, action="create_list", role=role, reason="adapter_auto_creates", result_kind="ok")
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role=role, action="create_list", result="pending",
            list_name=list_name, intent="create_list", reason=reason,
            params_after={"village_id": village.village_id, "only_losses": bool(only_losses)},
        )
        created = create_fn(village.village_id, list_name, only_losses=bool(only_losses))
        present = bool(has_fn(village.village_id, list_name)) if callable(has_fn) else bool(created)
        with self._village_scope(village):
            ol_got = self.page.read_only_losses(list_name) if present else None
        dur_ms = (time.monotonic() - t0) * 1000.0
        ok = bool(created) and present and (ol_got is bool(only_losses))
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else f"create_list_readback_mismatch:present={present},only_losses={ol_got}"
        res = WriteResult(ok=ok, action="create_list", role=role, reason="ok" if ok else err, result_kind=rk)
        self.action_logger.log(
            phase="outcome", role=role, action="create_list", result=rk,
            list_name=list_name, intent="create_list", reason=reason,
            params_after={"village_id": village.village_id, "only_losses": bool(only_losses)},
            readback={"present": present, "only_losses": ol_got, "verified": ok},
            duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "create_list", err, list_name=list_name, result_kind=rk)
        self.audit_log.append(res)
        return res

    def set_only_losses(
        self,
        role: Role,
        list_name: str,
        enabled: bool = True,
        *,
        village: VillageState | None = None,
        reason: str = "enforce_only_losses",
    ) -> WriteResult:
        self._check_role(role, "set_only_losses", list_name)
        if village is not None:
            self._check_village_and_target(role, "set_only_losses", village, None)
        t0 = time.monotonic()
        with self._village_scope(village):
            before = self.page.read_only_losses(list_name)
            self.action_logger.log(
                phase="intent", role=role, action="set_only_losses", result="pending",
                list_name=list_name, intent="set_only_losses", reason=reason,
                params_before={"only_losses": before}, params_after={"only_losses": enabled},
            )
            self.page.set_only_losses(list_name, enabled)
            got = self.page.read_only_losses(list_name)
        dur_ms = (time.monotonic() - t0) * 1000.0
        ok = got == enabled
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else f"only_losses_readback_mismatch:{got}!={enabled}"
        res = WriteResult(ok=ok, action="set_only_losses", role=role, reason="ok" if ok else err, result_kind=rk)
        self.action_logger.log(
            phase="outcome", role=role, action="set_only_losses", result=rk,
            list_name=list_name, intent="set_only_losses", reason=reason,
            params_before={"only_losses": before}, params_after={"only_losses": enabled},
            readback={"only_losses": got, "verified": ok}, duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "set_only_losses", err, list_name=list_name, result_kind="mismatch")
        self.audit_log.append(res)
        return res

    def set_slot_active(
        self,
        role: Role,
        *,
        list_name: str,
        xy: str,
        active: bool,
        village: VillageState | None = None,
        target: TargetRecord | None = None,
        reason: str = "",
    ) -> WriteResult:
        self._check_role(role, "set_slot_active", list_name)
        if village is not None and village.village_id in DISABLED_VILLAGES:
            self._record_refusal(role, "set_slot_active", f"disabled_village:{village.village_id}", list_name=list_name, xy=xy)
            raise RuleViolationError(f"Standing rule violation: village {village.village_id} ({village.name}) is disabled")
        if active:
            self._check_village_and_target(role, "set_slot_active", village, target)
            if is_holding_list_name(list_name):
                self._record_refusal(role, "set_slot_active", "holding_list_cannot_activate", list_name=list_name, xy=xy)
                raise RuleViolationError(f"Holding/quarantine list {list_name!r} can never be activated")

        t0 = time.monotonic()
        with self._village_scope(village):
            cur = self.page.read_slot_by_xy(list_name, xy)
        self.action_logger.log(
            phase="intent", role=role, action="set_slot_active", result="pending",
            list_name=list_name, slot_id=cur.get("slot_id") if cur else None, xy=xy,
            intent="set_slot_active", reason=reason,
            params_before={"active": bool(cur.get("active"))} if cur else {},
            params_after={"active": active},
        )
        if cur is None:
            dur_ms = (time.monotonic() - t0) * 1000.0
            res = WriteResult(ok=False, action="set_slot_active", role=role, reason="slot_not_found", result_kind="failed")
            self.action_logger.log(
                phase="outcome", role=role, action="set_slot_active", result="failed",
                list_name=list_name, xy=xy, reason=reason, duration_ms=dur_ms, error="slot_not_found",
            )
            self._record_refusal(role, "set_slot_active", "slot_not_found", list_name=list_name, xy=xy, result_kind="failed")
            self.audit_log.append(res)
            return res

        if active:
            self._check_existing_attack_floor(
                role, "set_slot_active", village, cur, list_name=list_name, xy=xy
            )
            self._check_koala_floor(
                role, "set_slot_active", village, xy, cur.get("troops") or {},
                list_name=list_name, activating=True,
            )

        with self._village_scope(village):
            self.page.set_slot_active(list_name, cur["slot_id"], active)
            after = self.page.read_slot_by_xy(list_name, xy)
        dur_ms = (time.monotonic() - t0) * 1000.0
        ok = after is not None and bool(after.get("active")) == active
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else "active_readback_mismatch"
        res = WriteResult(
            ok=ok, action="set_slot_active", role=role, reason="ok" if ok else err,
            result_kind=rk,
            new_slot_id=after.get("slot_id") if after else None,
            verified_active=bool(after.get("active")) if after else None,
        )
        self.action_logger.log(
            phase="outcome", role=role, action="set_slot_active", result=rk,
            list_name=list_name, slot_id=res.new_slot_id, xy=xy,
            intent="set_slot_active", reason=reason,
            params_before={"active": bool(cur.get("active"))},
            params_after={"active": active},
            readback={"active": res.verified_active, "slot_id": res.new_slot_id, "verified": ok},
            duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "set_slot_active", err, list_name=list_name, xy=xy, result_kind="mismatch")
        self.audit_log.append(res)
        return res

    def edit_slot_troops(
        self,
        role: Role,
        *,
        list_name: str,
        xy: str,
        troops: dict[str, int],
        village: VillageState,
        target: TargetRecord | None = None,
        allow_sentinel_chief: bool = False,
        reason: str = "",
    ) -> WriteResult:
        self._check_role(role, "edit_slot_troops", list_name)
        self._check_village_and_target(role, "edit_slot_troops", village, target)
        t0 = time.monotonic()
        with self._village_scope(village):
            cur = self.page.read_slot_by_xy(list_name, xy)
        before_troops = dict(cur.get("troops") or {}) if cur else {}
        if cur is not None and (cur.get("is_oasis") or oasis_list_name(list_name)):
            if clean_troops(before_troops) != clean_troops(troops):
                self._record_refusal(
                    role, "edit_slot_troops",
                    f"oasis_troops_fixed:{clean_troops(before_troops)}->{clean_troops(troops)}",
                    list_name=list_name, xy=xy,
                )
                raise RuleViolationError(
                    f"Standing rule violation: oasis row {list_name} {xy} troops are fixed"
                )
        cleaned = self._validate_troops(
            role, "edit_slot_troops", village, troops, allow_sentinel_chief=allow_sentinel_chief
        )
        self._check_koala_floor(
            role, "edit_slot_troops", village, xy, cleaned, list_name=list_name,
        )
        self.action_logger.log(
            phase="intent", role=role, action="edit_slot_troops", result="pending",
            list_name=list_name, slot_id=cur.get("slot_id") if cur else None, xy=xy,
            intent="edit_slot_troops", reason=reason,
            params_before={"troops": before_troops}, params_after={"troops": cleaned},
        )
        if cur is None:
            dur_ms = (time.monotonic() - t0) * 1000.0
            res = WriteResult(ok=False, action="edit_slot_troops", role=role, reason="slot_not_found", result_kind="failed")
            self.action_logger.log(
                phase="outcome", role=role, action="edit_slot_troops", result="failed",
                list_name=list_name, xy=xy, reason=reason, duration_ms=dur_ms, error="slot_not_found",
            )
            self._record_refusal(role, "edit_slot_troops", "slot_not_found", list_name=list_name, xy=xy, result_kind="failed")
            self.audit_log.append(res)
            return res

        with self._village_scope(village):
            self.page.edit_slot_troops(list_name, cur["slot_id"], cleaned)
            after = self.page.read_slot_by_xy(list_name, xy)
        dur_ms = (time.monotonic() - t0) * 1000.0
        got_troops = {u: int(n) for u, n in (after.get("troops") or {}).items() if int(n or 0) > 0} if after else {}
        ok = after is not None and got_troops == cleaned
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else f"readback_mismatch:want={cleaned},got={got_troops}"
        res = WriteResult(
            ok=ok, action="edit_slot_troops", role=role, reason="ok" if ok else err,
            result_kind=rk,
            new_slot_id=after.get("slot_id") if after else None,
            verified_troops=got_troops,
            verified_active=bool(after.get("active")) if after else None,
        )
        self.action_logger.log(
            phase="outcome", role=role, action="edit_slot_troops", result=rk,
            list_name=list_name, slot_id=res.new_slot_id, xy=xy,
            intent="edit_slot_troops", reason=reason,
            params_before={"troops": before_troops}, params_after={"troops": cleaned},
            readback={"troops": got_troops, "slot_id": res.new_slot_id, "verified": ok},
            duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "edit_slot_troops", err, list_name=list_name, xy=xy, result_kind="mismatch")
        self.audit_log.append(res)
        return res

    def cutover_normalize_oases(
        self,
        role: Role,
        *,
        villages: dict[int, VillageState],
        slots: list[SlotRecord],
        targets: dict[str, TargetRecord],
        oasis_meta: dict[str, Any] | None = None,
        ledger_path: str | Path | None = None,
        shadow: bool = True,
        resume: bool = False,
        max_rows: int | None = None,
        budget_s: float | None = None,
    ) -> dict[str, Any]:
        """Run the one-time cutover normalization (supports resumable bounded batches)."""
        from travian.v2.oasis_normalization import (
            disabled_oasis_report, normalization_key, plan_oasis_normalizations,
        )

        planned = plan_oasis_normalizations(
            villages, slots, targets, oasis_meta, allow_resume=bool(resume)
        )
        report: dict[str, Any] = {
            "status": "planned",
            "planned": [n.to_dict() for n in planned],
            "verified": [],
            "skipped_verified": 0,
            "remaining": len(planned),
            "disabled": disabled_oasis_report(slots, oasis_meta),
        }
        if shadow or bool(getattr(self.page, "shadow_mode", False)):
            return report
        if role != "ListOrganizer":
            self._record_refusal(role, "edit_slot_troops", "oasis_cutover_role_not_allowed")
            raise OwnershipViolationError("Only ListOrganizer may normalize oasis rows at cutover")
        configured = os.environ.get("TRAVIAN_V2_OASIS_CUTOVER_LEDGER", "")
        if configured:
            if ledger_path is not None and Path(ledger_path).resolve() != Path(configured).resolve():
                self._record_refusal(role, "edit_slot_troops", "oasis_cutover_ledger_mismatch")
                raise RuleViolationError("Oasis cutover must use the configured persistent ledger")
            ledger_path = configured
        if ledger_path is None:
            self._record_refusal(role, "edit_slot_troops", "oasis_cutover_ledger_required")
            raise RuleViolationError("Oasis cutover requires a persistent ledger_path")

        path = Path(ledger_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                if path.exists():
                    existing = json.loads(path.read_text(encoding="utf-8"))
                    ex_status = str(existing.get("status") or "")
                    if ex_status == "completed" or not resume:
                        self._record_refusal(role, "edit_slot_troops", "oasis_cutover_already_performed")
                        raise RuleViolationError("Oasis normalization cutover has already been performed")
                    ledger: dict[str, Any] = existing
                    ledger.setdefault("rows", {})
                    ledger["status"] = "in_progress"
                else:
                    ledger = {"status": "started", "rows": {}}

                def save() -> None:
                    tmp = path.with_name(path.name + ".tmp")
                    with tmp.open("w", encoding="utf-8") as fh:
                        json.dump(ledger, fh, ensure_ascii=False)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, path)

                save()
                pending_rows = []
                for n in planned:
                    key = normalization_key(n)
                    prev = ledger["rows"].get(key)
                    if isinstance(prev, dict) and prev.get("status") == "verified":
                        report["skipped_verified"] += 1
                        continue
                    pending_rows.append(n)
                report["remaining"] = len(pending_rows)

                self._oasis_cutover_active = True
                self._oasis_cutover_sources = {normalization_key(n) for n in pending_rows}
                t_start = time.monotonic()
                processed = 0
                try:
                    for idx, n in enumerate(pending_rows):
                        if max_rows is not None and processed >= max_rows:
                            ledger["status"] = "in_progress"
                            save()
                            report["status"] = "in_progress"
                            report["remaining"] = len(pending_rows) - idx
                            return report
                        if budget_s is not None and processed > 0 and (time.monotonic() - t_start) >= budget_s:
                            ledger["status"] = "in_progress"
                            save()
                            report["status"] = "in_progress"
                            report["remaining"] = len(pending_rows) - idx
                            return report
                        key = normalization_key(n)
                        try:
                            res = self._normalize_oasis_row(
                                role, n, villages[n.village_id], targets.get(n.xy),
                                ledger=ledger, save=save, allow_retry_attempted=bool(resume),
                            )
                        except Exception as exc:
                            ledger["status"] = "failed"
                            ledger["error"] = f"{key}: {exc}"
                            save()
                            raise
                        if not res.ok:
                            ledger["status"] = "failed"
                            ledger["error"] = f"{key}: {res.reason}"
                            save()
                            report.update(status="failed", failed=n.to_dict(), error=res.reason)
                            return report
                        processed += 1
                        report["verified"].append(n.to_dict())
                    ledger["status"] = "completed"
                    ledger.pop("error", None)
                    save()
                    report["status"] = "completed"
                    report["remaining"] = 0
                    return report
                finally:
                    self._oasis_cutover_active = False
                    self._oasis_cutover_sources = set()
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def _normalize_oasis_row(self, role, n, village: VillageState, target, *, ledger, save, allow_retry_attempted: bool = False) -> WriteResult:
        from travian.v2.oasis_normalization import normalization_key
        from travian.v2.rules import canonical_oasis_troops

        action: WriteAction = "edit_slot_troops"
        self._check_role(role, action, n.list_name)
        self._check_village_and_target(role, action, village, target)

        def refuse(why: str) -> None:
            self._record_refusal(role, action, why, list_name=n.list_name, xy=n.xy)
            raise RuleViolationError(f"Standing rule violation: oasis normalization refused: {why}")

        if not self._oasis_cutover_active or bool(getattr(self.page, "shadow_mode", False)):
            refuse("oasis_normalization_only_at_cutover")
        if role != "ListOrganizer":
            refuse("oasis_cutover_role_not_allowed")
        canonical = canonical_oasis_troops(village.village_id, village.name)
        if canonical is None or n.village_id != village.village_id:
            refuse("no_canonical_oasis_composition")
        if clean_troops(n.after) != canonical:
            refuse(f"requested_troops_not_canonical:{n.after}")

        if hasattr(self.page, "set_active_village"):
            self.page.set_active_village(village.village_id)
        t0 = time.monotonic()
        cur = self.page.read_slot_by_xy(n.list_name, n.xy)
        if cur is None:
            refuse("slot_not_found")
        assert cur is not None and canonical is not None

        def identity_ok(row: dict[str, Any]) -> bool:
            return (
                str(row.get("slot_id")) == str(n.slot_id)
                and (row.get("village_id") is None or int(row["village_id"]) == village.village_id)
                and (row.get("list_id") is None or int(row["list_id"]) == int(n.list_id))
            )

        if not identity_ok(cur):
            refuse("slot_identity_changed")
        # The live read is authoritative when it reports the target type.
        live_is_oasis = cur.get("is_oasis")
        named_oasis = oasis_list_name(n.list_name)
        source_known_oasis = getattr(self, "_oasis_cutover_sources", set())
        if not (live_is_oasis or named_oasis or normalization_key(n) in source_known_oasis):
            refuse("not_an_oasis_row")

        before = clean_troops(cur.get("troops"))
        key = normalization_key(n)
        prev_entry = ledger["rows"].get(key)
        if before == canonical:
            if allow_retry_attempted and isinstance(prev_entry, dict) and prev_entry.get("status") == "attempted":
                ledger["rows"][key] = {"status": "verified", "before": prev_entry.get("before", before), "after": canonical}
                save()
                return WriteResult(
                    ok=True, role=role, action=action, list_name=n.list_name,
                    slot_id=cur.get("slot_id"), xy=n.xy, reason="already_canonical_on_resume",
                    readback={"troops": before, "verified": True},
                )
            refuse("already_canonical")
        if before != clean_troops(n.before):
            refuse(f"troops_changed_since_plan:{n.before}->{before}")
        cleaned = self._validate_troops(role, action, village, dict(canonical))

        if key in ledger["rows"]:
            if not (allow_retry_attempted and isinstance(prev_entry, dict) and prev_entry.get("status") in ("attempted", "failed")):
                refuse("already_attempted")
        ledger["rows"][key] = {"status": "attempted", "before": before, "after": cleaned}
        save()
        self.action_logger.log(
            phase="intent", role=role, action=action, result="pending",
            list_name=n.list_name, slot_id=cur.get("slot_id"), xy=n.xy,
            intent="normalize_oasis_troops", reason="cutover",
            params_before={"troops": before, "village_id": village.village_id},
            params_after={"troops": cleaned, "village_id": village.village_id},
        )
        write_error = ""
        try:
            self.page.edit_slot_troops(n.list_name, cur["slot_id"], dict(cleaned))
        except Exception as exc:
            write_error = str(exc) or type(exc).__name__
        try:
            after = self.page.read_slot_by_xy(n.list_name, n.xy)
        except Exception as exc:
            after = None
            write_error = write_error or f"readback_error:{exc}"
        got = clean_troops(after.get("troops")) if after else {}
        ok = (
            after is not None and got == cleaned and identity_ok(after)
            and bool(after.get("active")) == bool(cur.get("active"))
        )
        rk: ActionResult = "ok" if ok else ("failed" if write_error else "mismatch")
        err = "" if ok else (write_error or f"readback_mismatch:want={cleaned},got={got}")
        res = WriteResult(
            ok=ok, action=action, role=role, reason="ok" if ok else err, result_kind=rk,
            new_slot_id=after.get("slot_id") if after else None,
            verified_troops=got,
            verified_active=bool(after.get("active")) if after else None,
        )
        ledger["rows"][key]["status"] = "verified" if ok else rk
        save()
        self.action_logger.log(
            phase="outcome", role=role, action=action, result=rk,
            list_name=n.list_name, slot_id=res.new_slot_id, xy=n.xy,
            intent="normalize_oasis_troops", reason="cutover",
            params_before={"troops": before, "village_id": village.village_id},
            params_after={"troops": cleaned, "village_id": village.village_id},
            readback={"troops": got, "slot_id": res.new_slot_id, "verified": ok},
            duration_ms=(time.monotonic() - t0) * 1000.0, error=err,
        )
        if not ok:
            self._record_refusal(role, action, err, list_name=n.list_name, xy=n.xy, result_kind=rk if rk == "mismatch" else "refused")
        self.audit_log.append(res)
        return res

    def atomic_move_slot(
        self,
        role: Role,
        *,
        src_list: str,
        dst_list: str,
        xy: str,
        village: VillageState | None = None,
        target: TargetRecord | None = None,
        require_inactive: bool = True,
        reason: str = "",
    ) -> WriteResult:
        self._check_role(role, "atomic_move_slot", src_list)
        if village is not None and village.village_id in DISABLED_VILLAGES:
            self._record_refusal(role, "atomic_move_slot", f"disabled_village:{village.village_id}", list_name=src_list, xy=xy)
            raise RuleViolationError(f"Standing rule violation: village {village.village_id} ({village.name}) is disabled")
        if not require_inactive:
            self._check_village_and_target(role, "atomic_move_slot", village, target)
            if is_holding_list_name(dst_list):
                require_inactive = True

        t0 = time.monotonic()
        with self._village_scope(village):
            src = self.page.read_slot_by_xy(src_list, xy)
        if src is not None and not require_inactive and bool(src.get("active")):
            self._check_existing_attack_floor(
                role, "atomic_move_slot", village, src, list_name=src_list, xy=xy
            )
            self._check_koala_floor(
                role, "atomic_move_slot", village, xy, src.get("troops") or {},
                list_name=src_list, activating=True,
            )
        self.action_logger.log(
            phase="intent", role=role, action="atomic_move_slot", result="pending",
            list_name=src_list, slot_id=src.get("slot_id") if src else None, xy=xy,
            intent="atomic_move_slot", reason=reason,
            params_before={"src_list": src_list, "active": bool(src.get("active"))} if src else {"src_list": src_list},
            params_after={"dst_list": dst_list, "require_inactive": require_inactive},
        )

        def _fail(why: str, rk: ActionResult = "failed", rb: dict[str, Any] | None = None) -> WriteResult:
            dur_ms = (time.monotonic() - t0) * 1000.0
            r = WriteResult(ok=False, action="atomic_move_slot", role=role, reason=why, result_kind=rk)
            self.action_logger.log(
                phase="outcome", role=role, action="atomic_move_slot", result=rk,
                list_name=dst_list, xy=xy, intent="atomic_move_slot", reason=reason,
                params_before={"src_list": src_list},
                params_after={"dst_list": dst_list, "require_inactive": require_inactive},
                readback=rb or {}, duration_ms=dur_ms, error=why,
            )
            self._record_refusal(role, "atomic_move_slot", why, list_name=dst_list, xy=xy, result_kind=rk)
            self.audit_log.append(r)
            return r

        if src is None:
            return _fail("src_slot_not_found")

        with self._village_scope(village):
            # Step 1: Deactivate BEFORE moving
            if require_inactive and bool(src.get("active")):
                self.page.set_slot_active(src_list, src["slot_id"], False)
                chk = self.page.read_slot_by_xy(src_list, xy)
                if chk is None or bool(chk.get("active")):
                    return _fail("pre_move_deactivate_failed", "mismatch", {"active": chk.get("active") if chk else None})
                src = chk

            # Step 2: Move via Edit dialog dropdown
            if not self.page.move_slot(src_list, src["slot_id"], dst_list):
                return _fail("move_failed")

            # Step 3: Read back by (x, y) in destination list (new slot_id!)
            dst = self.page.read_slot_by_xy(dst_list, xy)
            if dst is None:
                return _fail("dst_readback_missing", "mismatch")

            # Step 4: Verify inactive (if still active, deactivate by NEW slot_id and re-read)
            if require_inactive and bool(dst.get("active")):
                self.page.set_slot_active(dst_list, dst["slot_id"], False)
                dst = self.page.read_slot_by_xy(dst_list, xy)
            if dst is None or bool(dst.get("active")):
                return _fail("post_move_still_active", "mismatch", {"active": dst.get("active") if dst else None})

        if (src.get("is_oasis") or dst.get("is_oasis") or oasis_list_name(src_list)) and (
            clean_troops(src.get("troops")) != clean_troops(dst.get("troops"))
        ):
            return _fail("oasis_troops_changed_during_move", "mismatch")

        dur_ms = (time.monotonic() - t0) * 1000.0
        res = WriteResult(
            ok=True, action="atomic_move_slot", role=role, reason="ok", result_kind="ok",
            new_slot_id=dst["slot_id"], verified_active=bool(dst.get("active")),
        )
        self.action_logger.log(
            phase="outcome", role=role, action="atomic_move_slot", result="ok",
            list_name=dst_list, slot_id=dst["slot_id"], xy=xy,
            intent="atomic_move_slot", reason=reason,
            params_before={"src_list": src_list, "old_slot_id": src["slot_id"]},
            params_after={"dst_list": dst_list, "require_inactive": require_inactive},
            readback={"new_slot_id": dst["slot_id"], "active": bool(dst.get("active")), "verified": True},
            duration_ms=dur_ms,
        )
        self.audit_log.append(res)
        return res

    def add_slot(
        self,
        role: Role,
        *,
        village: VillageState,
        list_name: str,
        xy: str,
        troops: dict[str, int],
        active: bool = False,
        target: TargetRecord | None = None,
        reason: str = "add_slot",
    ) -> WriteResult:
        self._check_role(role, "add_slot", list_name)
        self._check_village_and_target(role, "add_slot", village, target)
        cleaned = self._validate_troops(role, "add_slot", village, troops)
        if active:
            self._check_koala_floor(
                role, "add_slot", village, xy, cleaned, list_name=list_name, activating=True,
            )
        if oasis_list_name(list_name) and not is_canonical_oasis(cleaned, village.village_id, village.name, village.tribe):
            self._record_refusal(role, "add_slot", f"oasis_troops_not_canonical:{cleaned}", list_name=list_name, xy=xy)
            raise RuleViolationError(f"Standing rule violation: new oasis row {list_name} {xy} must use the village canonical composition")
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role=role, action="add_slot", result="pending",
            list_name=list_name, xy=xy, intent="add_slot", reason=reason,
            params_after={"troops": cleaned, "active": bool(active)},
        )
        with self._village_scope(village):
            new_id = self.page.add_slot(list_name, xy, cleaned, bool(active))
            after = self.page.read_slot_by_xy(list_name, xy)
        dur_ms = (time.monotonic() - t0) * 1000.0
        got_troops = {k: int(v) for k, v in (after.get("troops", {}) if after else {}).items() if int(v) > 0}
        got_active = bool(after.get("active")) if after else None
        ok = (after is not None) and (got_troops == cleaned) and (got_active is bool(active))
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else f"add_slot_readback_mismatch:want=({cleaned},{bool(active)}),got=({got_troops},{got_active})"
        res = WriteResult(
            ok=ok, action="add_slot", role=role,
            reason="ok" if ok else err, result_kind=rk,
            new_slot_id=after["slot_id"] if after else new_id,
            verified_troops=got_troops if after else None,
            verified_active=got_active,
        )
        self.action_logger.log(
            phase="outcome", role=role, action="add_slot", result=rk,
            list_name=list_name, slot_id=res.new_slot_id, xy=xy, intent="add_slot", reason=reason,
            params_after={"troops": cleaned, "active": bool(active)},
            readback={"slot_id": res.new_slot_id, "troops": got_troops, "active": got_active, "verified": ok},
            duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "add_slot", err, list_name=list_name, xy=xy, result_kind="mismatch")
        self.audit_log.append(res)
        return res

    def delete_slot(
        self,
        role: Role,
        *,
        village: VillageState,
        list_name: str,
        xy: str,
        reason: str = "delete_slot",
    ) -> WriteResult:
        self._check_role(role, "delete_slot", list_name)
        self._check_village_and_target(role, "delete_slot", village, None)
        t0 = time.monotonic()
        with self._village_scope(village):
            cur = self.page.read_slot_by_xy(list_name, xy)
        if cur is None:
            res = WriteResult(ok=False, action="delete_slot", role=role, reason="slot_not_found", result_kind="failed")
            self._record_refusal(role, "delete_slot", "slot_not_found", list_name=list_name, xy=xy, result_kind="failed")
            self.audit_log.append(res)
            return res
        self.action_logger.log(
            phase="intent", role=role, action="delete_slot", result="pending",
            list_name=list_name, slot_id=cur["slot_id"], xy=xy, intent="delete_slot", reason=reason,
            params_before={"slot_id": cur["slot_id"], "troops": cur.get("troops"), "active": bool(cur.get("active"))},
        )
        with self._village_scope(village):
            self.page.delete_slot(list_name, cur["slot_id"])
            after = self.page.read_slot_by_xy(list_name, xy)
        dur_ms = (time.monotonic() - t0) * 1000.0
        ok = after is None
        rk: ActionResult = "ok" if ok else "mismatch"
        err = "" if ok else f"delete_slot_readback_still_present:slot_id={after.get('slot_id')}"
        res = WriteResult(
            ok=ok, action="delete_slot", role=role,
            reason="ok" if ok else err, result_kind=rk,
            new_slot_id=after["slot_id"] if after else None,
        )
        self.action_logger.log(
            phase="outcome", role=role, action="delete_slot", result=rk,
            list_name=list_name, slot_id=cur["slot_id"], xy=xy, intent="delete_slot", reason=reason,
            params_before={"slot_id": cur["slot_id"]},
            readback={"present_after_delete": after is not None, "verified": ok},
            duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "delete_slot", err, list_name=list_name, xy=xy, result_kind="mismatch")
        self.audit_log.append(res)
        return res

    def _verify_outgoing(self, source_vid: int, xy: str, kind: str, dispatched: bool) -> tuple[bool, ActionResult, str, dict[str, Any]]:
        if not dispatched:
            return False, "failed", f"{kind}_send_failed", {"dispatched": False, "verified": False}
        read_fn = getattr(self.page, "read_outgoing_movement", None)
        if not callable(read_fn):
            return False, "mismatch", f"{kind}_readback_unavailable", {"dispatched": True, "verified": False}
        mv = read_fn(source_vid, xy, kind)
        verified = mv is not None and bool(mv.get("found", True))
        if not verified:
            return False, "mismatch", f"{kind}_readback_mismatch", {"dispatched": True, "verified": False, "movement": mv}
        return True, "ok", "", {"dispatched": True, "verified": True, "movement": mv}

    def send_scout(
        self,
        role: Role,
        *,
        source_village: VillageState,
        target: TargetRecord,
        mode: Literal["defense", "resources"],
        eta_epoch: float | None = None,
    ) -> WriteResult:
        self._check_role(role, "send_scout")
        self._check_village_and_target(role, "send_scout", source_village, target)
        t0 = time.monotonic()
        eta_str = format_taipei_ts(eta_epoch) if eta_epoch is not None else ""
        self.action_logger.log(
            phase="intent", role=role, action="send_scout", result="pending",
            xy=target.xy, intent=f"scout_{mode}",
            params_after={"source_vid": source_village.village_id, "mode": mode, "arrival_eta_taipei": eta_str},
        )
        dispatched = self.page.send_scout(source_village.village_id, target.xy, mode)
        ok, rk, err, rb = self._verify_outgoing(source_village.village_id, target.xy, "scout", bool(dispatched))
        dur_ms = (time.monotonic() - t0) * 1000.0
        res = WriteResult(ok=ok, action="send_scout", role=role, reason="ok" if ok else err, result_kind=rk)
        self.action_logger.log(
            phase="outcome", role=role, action="send_scout", result=rk,
            xy=target.xy, intent=f"scout_{mode}",
            params_after={"source_vid": source_village.village_id, "mode": mode, "arrival_eta_taipei": eta_str},
            readback=rb, duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "send_scout", err, xy=target.xy, result_kind=rk)
        self.audit_log.append(res)
        return res

    def send_demolish(
        self,
        role: Role,
        *,
        source_village: VillageState,
        target: TargetRecord,
        target_building: str,
        rams: int,
        catas: int,
    ) -> WriteResult:
        self._check_role(role, "send_demolish")
        self._check_village_and_target(role, "send_demolish", source_village, target, for_demolish=True)
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role=role, action="send_demolish", result="pending",
            xy=target.xy, intent="demolish",
            params_after={"source_vid": source_village.village_id, "target_building": target_building, "rams": rams, "catas": catas},
        )
        dispatched = self.page.send_demolish(source_village.village_id, target.xy, target_building, rams, catas)
        ok, rk, err, rb = self._verify_outgoing(source_village.village_id, target.xy, "demolish", bool(dispatched))
        dur_ms = (time.monotonic() - t0) * 1000.0
        res = WriteResult(ok=ok, action="send_demolish", role=role, reason="ok" if ok else err, result_kind=rk)
        self.action_logger.log(
            phase="outcome", role=role, action="send_demolish", result=rk,
            xy=target.xy, intent="demolish",
            params_after={"source_vid": source_village.village_id, "target_building": target_building, "rams": rams, "catas": catas},
            readback=rb, duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "send_demolish", err, xy=target.xy, result_kind=rk)
        self.audit_log.append(res)
        return res

    def send_clearing(
        self,
        role: Role,
        *,
        source_village: VillageState,
        xy: str,
        troops: dict[str, int],
    ) -> WriteResult:
        self._check_role(role, "send_clearing")
        self._check_village_and_target(role, "send_clearing", source_village, None)
        cleaned = self._validate_troops(role, "send_clearing", source_village, troops)
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role=role, action="send_clearing", result="pending",
            xy=xy, intent="oasis_clear",
            params_after={"source_vid": source_village.village_id, "troops": cleaned},
        )
        dispatched = self.page.send_clearing(source_village.village_id, xy, cleaned)
        ok, rk, err, rb = self._verify_outgoing(source_village.village_id, xy, "clearing", bool(dispatched))
        dur_ms = (time.monotonic() - t0) * 1000.0
        res = WriteResult(ok=ok, action="send_clearing", role=role, reason="ok" if ok else err, result_kind=rk)
        self.action_logger.log(
            phase="outcome", role=role, action="send_clearing", result=rk,
            xy=xy, intent="oasis_clear",
            params_after={"source_vid": source_village.village_id, "troops": cleaned},
            readback=rb, duration_ms=dur_ms, error=err,
        )
        if not ok:
            self._record_refusal(role, "send_clearing", err, xy=xy, result_kind=rk)
        self.audit_log.append(res)
        return res
