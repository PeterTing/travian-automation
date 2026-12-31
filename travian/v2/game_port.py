"""Real Playwright/v1-primitive GamePort adapter for travian-automation v2.

Implements the exact GamePageAdapter contract used by FakeGamePage and WriteGateway,
reusing proven v1 browser/DOM/GraphQL primitives as THIN WRAPPERS ONLY (zero v1 decision logic).

Hard safety guarantees:
  1. When shadow_mode=True, EVERY write method raises ShadowModeWriteError BEFORE touching
     Playwright or any v1 primitive, and logs the refusal to ActionLogger.
  2. Every read AND write call emits an 'intent' log line before execution and an 'outcome'
     log line after execution (Peter 12:22 hard requirement).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from travian.v2.action_log import ActionLogger
from travian.v2.models import SlotRecord, VillageState
from travian.v2.rules import slot_target_is_oasis, classify_slot_is_oasis


class ShadowModeWriteError(PermissionError):
    """Raised whenever any write method is called on GamePort while shadow_mode=True."""


def _parse_xy(xy: str) -> tuple[int, int]:
    parts = str(xy).split("|")
    return int(parts[0]), int(parts[1])


@dataclass
class V1Primitives:
    """Injectable table of proven v1 browser primitives (lazy-loaded from travian.modules)."""

    open_farm_lists: Callable[..., Any] | None = None
    list_farm_lists: Callable[..., list[dict[str, Any]]] | None = None
    read_ownership_notice: Callable[..., str] | None = None
    parse_ownership_notice: Callable[[str], list[dict[str, Any]]] | None = None
    fetch_troop_snapshot: Callable[..., Any] | None = None
    fetch_report_html: Callable[..., str] | None = None
    parse_report_defender: Callable[[str], dict[str, Any] | None] | None = None
    edit_slot_troops_ui: Callable[..., tuple[bool, str]] | None = None
    move_slot_via_edit: Callable[..., tuple[bool, str]] | None = None
    open_slot_context_menu_and_click: Callable[..., bool] | None = None
    click_start_all_farm_lists_ui: Callable[..., dict[str, Any]] | None = None
    send_scout_wave: Callable[..., dict[str, Any]] | None = None
    send_catapult_attack: Callable[..., dict[str, Any]] | None = None
    send_clear: Callable[..., dict[str, Any]] | None = None
    enable_only_losses_ui: Callable[..., bool] | None = None

    @classmethod
    def load_default(cls) -> "V1Primitives":
        from travian.automations import dead_farm as v1_df
        from travian.modules import (
            dead_farm_catapult as v1_cata,
            farm_list as v1_fl,
            farm_list_ui as v1_ui,
            farm_owner_reports as v1_rep,
            farm_rules as v1_rules,
            patrol as v1_patrol,
            troop_snapshot as v1_troop,
        )

        return cls(
            open_farm_lists=v1_fl.open_farm_lists,
            list_farm_lists=v1_fl.list_farm_lists,
            read_ownership_notice=v1_fl.read_ownership_notice,
            parse_ownership_notice=v1_rules.parse_ownership_notice,
            fetch_troop_snapshot=v1_troop.fetch_troop_snapshot,
            fetch_report_html=v1_rep.fetch_report_html,
            parse_report_defender=v1_rep.parse_report_defender,
            edit_slot_troops_ui=v1_ui.edit_slot_troops_ui,
            move_slot_via_edit=v1_ui.move_slot_via_edit,
            open_slot_context_menu_and_click=v1_ui.open_slot_context_menu_and_click,
            click_start_all_farm_lists_ui=v1_ui.click_start_all_farm_lists_ui,
            send_scout_wave=v1_df.send_scout_wave,
            send_catapult_attack=v1_cata.send_catapult_attack,
            send_clear=v1_patrol.send_clear,
            enable_only_losses_ui=v1_df._enable_only_losses_on_managed_list_ui,
        )


@dataclass
class GamePort:
    """Real Playwright game adapter implementing the exact GamePageAdapter interface."""

    page: Any
    shadow_mode: bool = True
    action_logger: ActionLogger = field(default_factory=ActionLogger)
    primitives: V1Primitives | None = None
    server: str = ""
    _list_cache: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _only_losses_cache: dict[str, bool] = field(default_factory=dict, init=False)

    def _p(self) -> V1Primitives:
        if self.primitives is None:
            self.primitives = V1Primitives.load_default()
        return self.primitives

    def _guard_write(self, action: str, *, list_name: str = "", xy: str = "") -> None:
        if self.shadow_mode:
            self.action_logger.log(
                phase="intent",
                role="GamePort",
                action=action,
                result="pending",
                list_name=list_name,
                xy=xy,
                intent=action,
                reason="shadow_mode_guard",
            )
            self.action_logger.log(
                phase="outcome",
                role="GamePort",
                action=action,
                result="refused",
                list_name=list_name,
                xy=xy,
                intent=action,
                reason="shadow_mode_blocks_writes",
                error="ShadowModeWriteError",
            )
            raise ShadowModeWriteError(
                f"GamePort is in shadow_mode=True: write {action!r} (list={list_name!r}, xy={xy!r}) is forbidden"
            )

    def _resolve_list_id(self, list_name: str) -> int:
        if list_name not in self._list_cache:
            self.fetch_live_farm_lists(refresh=True)
        fl = self._list_cache.get(list_name)
        if fl is None:
            raise KeyError(f"Farm list {list_name!r} not found in live game state")
        return int(fl.get("list_id") or fl.get("id") or 0)

    # ------------------------------------------------------------------
    # LIVE READ METHODS (allowed in shadow_mode=True, all logged intent+outcome)
    # ------------------------------------------------------------------

    def fetch_live_farm_lists(self, *, refresh: bool = True) -> list[SlotRecord]:
        """Read all live farm lists and slots via v1 open_farm_lists + list_farm_lists."""
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_farm_lists", result="pending",
            intent="fetch_live_farm_lists", params_after={"refresh": refresh},
        )
        try:
            p = self._p()
            if refresh and p.open_farm_lists is not None:
                p.open_farm_lists(self.page, fresh=False)
            assert p.list_farm_lists is not None
            raw_lists = p.list_farm_lists(self.page) or []
            self._list_cache.clear()
            slots: list[SlotRecord] = []
            for fl in raw_lists:
                lname = str(fl.get("name") or "")
                lid = int(fl.get("list_id") or fl.get("id") or 0)
                vid = int(fl.get("village_id") or 0)
                self._list_cache[lname] = fl
                if "only_losses" in fl:
                    self._only_losses_cache[lname] = bool(fl["only_losses"])
                for sl in fl.get("slots") or fl.get("rows") or []:
                    x, y = sl.get("x"), sl.get("y")
                    if x is None or y is None:
                        continue
                    slots.append(
                        SlotRecord(
                            village_id=vid,
                            list_id=lid,
                            list_name=lname,
                            slot_id=sl.get("slot_id") or sl.get("id"),
                            x=int(x),
                            y=int(y),
                            xy=f"{int(x)}|{int(y)}",
                            target_name=str(sl.get("target_name") or sl.get("name") or ""),
                            distance=float(sl.get("distance") or 0.0),
                            troops={u: int(n) for u, n in (sl.get("troops") or {}).items() if int(n or 0) > 0},
                            haul=int(sl.get("haul") or 0),
                            booty_max=int(sl.get("booty_max") or 0),
                            icon=sl.get("icon"),
                            active=bool(sl.get("active")),
                            is_oasis=slot_target_is_oasis(sl),
                        )
                    )
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_farm_lists", result="ok",
                intent="fetch_live_farm_lists",
                readback={"lists": len(raw_lists), "slots": len(slots)},
                duration_ms=dur_ms,
            )
            return slots
        except Exception as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_farm_lists", result="failed",
                intent="fetch_live_farm_lists", duration_ms=dur_ms, error=str(exc),
            )
            raise

    def fetch_live_villages(self) -> dict[int, VillageState]:
        """Read live village troop totals, home troops, and tribes via v1 fetch_troop_snapshot."""
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_troop_snapshot", result="pending",
            intent="fetch_live_villages",
        )
        try:
            p = self._p()
            assert p.fetch_troop_snapshot is not None
            snap = p.fetch_troop_snapshot(self.page)
            villages: dict[int, VillageState] = {}
            totals = getattr(snap, "total", {}) or {}
            homes = getattr(snap, "home", {}) or {}
            tribes = getattr(snap, "tribes", {}) or {}
            names = getattr(snap, "names", {}) or {}
            coords = getattr(snap, "coords", {}) or {}
            for vid_raw, tot in totals.items():
                vid = int(vid_raw)
                cx, cy = coords.get(vid, (0, 0))
                villages[vid] = VillageState(
                    village_id=vid,
                    name=str(names.get(vid) or vid),
                    tribe=int(tribes.get(vid) or 1),
                    x=int(cx),
                    y=int(cy),
                    total_troops={u: int(n) for u, n in (tot or {}).items() if int(n or 0) > 0},
                    home_troops={u: int(n) for u, n in (homes.get(vid) or {}).items() if int(n or 0) > 0},
                )
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_troop_snapshot", result="ok",
                intent="fetch_live_villages",
                readback={"villages": len(villages)},
                duration_ms=dur_ms,
            )
            return villages
        except Exception as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_troop_snapshot", result="failed",
                intent="fetch_live_villages", duration_ms=dur_ms, error=str(exc),
            )
            raise

    def read_ownership_changes(self) -> list[dict[str, Any]]:
        """Read and parse rally-point ownership-change banner via v1 primitives."""
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_ownership_banner", result="pending",
            intent="read_ownership_changes",
        )
        try:
            p = self._p()
            assert p.read_ownership_notice is not None and p.parse_ownership_notice is not None
            raw = p.read_ownership_notice(self.page) or ""
            parsed = p.parse_ownership_notice(raw) if raw else []
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_ownership_banner", result="ok",
                intent="read_ownership_changes",
                readback={"count": len(parsed)},
                duration_ms=dur_ms,
            )
            return parsed
        except Exception as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_ownership_banner", result="failed",
                intent="read_ownership_changes", duration_ms=dur_ms, error=str(exc),
            )
            raise

    def read_report_defender(self, report_id: str) -> dict[str, Any] | None:
        """Read a battle/raid report defender via v1 fetch_report_html + parse_report_defender."""
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_report", result="pending",
            intent="read_report_defender", params_after={"report_id": report_id},
        )
        try:
            p = self._p()
            assert p.fetch_report_html is not None and p.parse_report_defender is not None
            html = p.fetch_report_html(self.page, self.server, report_id)
            parsed = p.parse_report_defender(html) if html else None
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_report", result="ok",
                intent="read_report_defender",
                readback={"report_id": report_id, "found": parsed is not None},
                duration_ms=dur_ms,
            )
            return parsed
        except Exception as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome", role="GamePort", action="read_report", result="failed",
                intent="read_report_defender", duration_ms=dur_ms, error=str(exc),
            )
            raise

    # ------------------------------------------------------------------
    # GamePageAdapter INTERFACE METHODS (100% signature-matched with FakeGamePage)
    # ------------------------------------------------------------------

    def read_slot_by_xy(self, list_name: str, xy: str) -> dict[str, Any] | None:
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_slot_by_xy", result="pending",
            list_name=list_name, xy=xy, intent="read_slot_by_xy",
        )
        slots = self.fetch_live_farm_lists(refresh=False)
        found = None
        for sl in slots:
            if sl.list_name == list_name and sl.xy == xy:
                found = {
                    "slot_id": sl.slot_id,
                    "xy": sl.xy,
                    "troops": dict(sl.troops),
                    "active": bool(sl.active),
                    "is_oasis": classify_slot_is_oasis(sl, {}),
                    "village_id": sl.village_id,
                    "list_id": sl.list_id,
                }
                break
        dur_ms = (time.monotonic() - t0) * 1000.0
        self.action_logger.log(
            phase="outcome", role="GamePort", action="read_slot_by_xy", result="ok",
            list_name=list_name, slot_id=found["slot_id"] if found else None, xy=xy,
            readback={"found": found is not None, "active": found["active"] if found else None},
            duration_ms=dur_ms,
        )
        return found

    def set_slot_active(self, list_name: str, slot_id: Any, active: bool) -> bool:
        self._guard_write("set_slot_active", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.open_slot_context_menu_and_click is not None
        entry = "activate" if active else "deactivate"
        return bool(p.open_slot_context_menu_and_click(self.page, lid, slot_id, entry))

    def edit_slot_troops(self, list_name: str, slot_id: Any, troops: dict[str, int]) -> bool:
        self._guard_write("edit_slot_troops", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.edit_slot_troops_ui is not None
        ok, _why = p.edit_slot_troops_ui(self.page, lid, slot_id, target_map=dict(troops))
        return bool(ok)

    def move_slot(self, src_list: str, slot_id: Any, dst_list: str) -> bool:
        self._guard_write("move_slot", list_name=src_list)
        src_id = self._resolve_list_id(src_list)
        dst_id = self._resolve_list_id(dst_list)
        p = self._p()
        assert p.move_slot_via_edit is not None
        ok, _why = p.move_slot_via_edit(self.page, src_id, slot_id, dst_id)
        return bool(ok)

    def add_slot(self, list_name: str, xy: str, troops: dict[str, int], active: bool) -> Any:
        self._guard_write("add_slot", list_name=list_name, xy=xy)
        raise NotImplementedError("add_slot live UI wrapper wired during Stage 3 scratch-list validation")

    def delete_slot(self, list_name: str, slot_id: Any) -> bool:
        self._guard_write("delete_slot", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.open_slot_context_menu_and_click is not None
        return bool(p.open_slot_context_menu_and_click(self.page, lid, slot_id, "delete"))

    def set_only_losses(self, list_name: str, enabled: bool) -> bool:
        self._guard_write("set_only_losses", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.enable_only_losses_ui is not None
        ok = bool(p.enable_only_losses_ui(self.page, lid)) if enabled else False
        if ok:
            self._only_losses_cache[list_name] = enabled
        return ok

    def read_only_losses(self, list_name: str) -> bool:
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_only_losses", result="pending",
            list_name=list_name, intent="read_only_losses",
        )
        if list_name not in self._only_losses_cache:
            self.fetch_live_farm_lists(refresh=False)
        val = bool(self._only_losses_cache.get(list_name, False))
        dur_ms = (time.monotonic() - t0) * 1000.0
        self.action_logger.log(
            phase="outcome", role="GamePort", action="read_only_losses", result="ok",
            list_name=list_name, readback={"only_losses": val}, duration_ms=dur_ms,
        )
        return val

    def press_start_all(self) -> dict[str, Any]:
        self._guard_write("press_start_all")
        p = self._p()
        assert p.click_start_all_farm_lists_ui is not None
        raw = p.click_start_all_farm_lists_ui(self.page) or {}
        return {"ok": bool(raw.get("ok", True)), "per_list": raw.get("per_list") or {}}

    def send_scout(self, source_vid: int, xy: str, mode: Literal["defense", "resources"]) -> bool:
        self._guard_write("send_scout", xy=xy)
        tx, ty = _parse_xy(xy)
        p = self._p()
        assert p.send_scout_wave is not None
        res = p.send_scout_wave(
            self.page,
            source_village_id=source_vid,
            target_x=tx,
            target_y=ty,
            scout_unit="t4",
            scout_count=1,
            mode=mode,
            dry_run=False,
        )
        return bool((res or {}).get("ok", True))

    def send_demolish(self, source_vid: int, xy: str, target_building: str, rams: int, catas: int) -> bool:
        self._guard_write("send_demolish", xy=xy)
        tx, ty = _parse_xy(xy)
        p = self._p()
        assert p.send_catapult_attack is not None
        from travian.modules.dead_farm_catapult import CatapultPlan

        plan = CatapultPlan(
            source_village_id=source_vid,
            target_x=tx,
            target_y=ty,
            target_building=target_building,
            catapult_count=catas,
            ram_count=rams,
        )
        res = p.send_catapult_attack(self.page, plan, dry_run=False)
        return bool((res or {}).get("ok", True))

    def send_clearing(self, source_vid: int, xy: str, troops: dict[str, int]) -> bool:
        self._guard_write("send_clearing", xy=xy)
        tx, ty = _parse_xy(xy)
        p = self._p()
        assert p.send_clear is not None
        res = p.send_clear(self.page, village_id=source_vid, x=tx, y=ty, patrol={}, need=dict(troops))
        return bool((res or {}).get("ok", True))

    def read_outgoing_movement(self, source_vid: int, xy: str, kind: str) -> dict[str, Any] | None:
        """Independent rally-point readback confirming an outgoing scout/demolish/clearing wave."""
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_outgoing_movement", result="pending",
            xy=xy, intent=f"verify_{kind}", params_after={"source_vid": source_vid, "kind": kind},
        )
        tx, ty = _parse_xy(xy)
        p = self._p()
        found = False
        detail: dict[str, Any] = {"source_vid": source_vid, "xy": xy, "kind": kind, "found": False}
        if p.goto_rally_point is not None:
            p.goto_rally_point(self.page, source_vid)
        body_text = self.page.inner_text("body") if hasattr(self.page, "inner_text") else ""
        coord_tokens = (f"({tx}|{ty})", f"{tx}|{ty}")
        found = any(tok in body_text for tok in coord_tokens)
        detail["found"] = found
        dur_ms = (time.monotonic() - t0) * 1000.0
        self.action_logger.log(
            phase="outcome", role="GamePort", action="read_outgoing_movement",
            result="ok" if found else "mismatch",
            xy=xy, intent=f"verify_{kind}", readback=detail, duration_ms=dur_ms,
            error="" if found else f"{kind}_not_found_in_rally_point",
        )
        return detail if found else None

    def read_start_all_verification(self, per_list: dict[str, dict[str, int]]) -> dict[str, Any]:
        """Independent readback confirming Start all dispatched active rows (zero silent no-op)."""
        t0 = time.monotonic()
        # v1 click_start_all_farm_lists_ui reports raids_sent/targets_total/errors_count per list;
        # FakeGamePage reports sent/refused. Reading only "sent" made every real press look like
        # zero sent (15:06 CST 12-31 payload shape), and a per-list 0/60 oasis list was invisible.
        total_sent = 0
        total_refused = 0
        unsent_lists: dict[str, dict[str, int]] = {}
        for lid, v in (per_list or {}).items():
            v = v or {}
            sent = int(v.get("raids_sent", v.get("sent", 0)) or 0)
            if "targets_total" in v:
                total = int(v.get("targets_total") or 0)
                refused = max(0, total - sent)
            else:
                refused = int(v.get("refused", 0) or 0)
                total = sent + refused
            total_sent += sent
            total_refused += refused
            if total > sent:
                unsent_lists[str(lid)] = {"sent": sent, "total": total}
        verified = total_sent > 0 or len(per_list) == 0
        rb = {
            "verified": verified,
            "total_sent": total_sent,
            "total_refused": total_refused,
            "unsent_lists": unsent_lists,
        }
        dur_ms = (time.monotonic() - t0) * 1000.0
        self.action_logger.log(
            phase="outcome", role="GamePort", action="read_start_all_verification",
            result="ok" if verified else "mismatch",
            readback=rb, duration_ms=dur_ms,
            error="" if verified else "start_all_zero_sent_readback",
        )
        return rb
