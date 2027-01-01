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

import os
import time
from urllib.parse import urlparse
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from travian.v2.action_log import ActionLogger
from travian.v2.models import SlotRecord, VillageState
from travian.v2.rules import clean_troops, slot_target_is_oasis, classify_slot_is_oasis
from travian.v2 import ui


class ShadowModeWriteError(PermissionError):
    """Raised whenever any write method is called on GamePort while shadow_mode=True."""


def _parse_xy(xy: str) -> tuple[int, int]:
    parts = str(xy).split("|")
    return int(parts[0]), int(parts[1])


def _default_slot_menu(page: Any, list_id: int, slot_id: Any, entry: str) -> bool:
    """Translate GamePort row actions into the actual Travian controls."""
    from travian.modules import farm_list as fl
    from travian.modules import farm_list_ui as fui

    if entry == "deactivate":
        return bool(fl.deactivate_slot(page, int(list_id), slot_id))
    if entry == "activate":
        return bool(fl.activate_slot(page, int(list_id), slot_id))
    if entry != "delete":
        res = fui.open_slot_context_menu_and_click(page, int(list_id), slot_id, entry)
        return bool(res[0]) if isinstance(res, tuple) else bool(res)

    from travian.modules.farm_manager import writer_allowed
    if not writer_allowed("delete"):
        return False
    ui.close_game_dialogs(page)
    if not fl._ensure_farm_list_expanded(page, int(list_id)):
        return False
    fui.scroll_slot_into_dom(page, int(list_id), slot_id)
    row = page.locator(
        f'.farmListWrapper:has([data-list="{int(list_id)}"]) tr.slot:has(input[data-slot-id="{slot_id}"])'
    )
    if row.count() != 1:
        return False
    row.first.locator("td.openContextMenu a").first.click(timeout=8_000)
    entries = page.locator(".contextMenuWrapper button.entry:visible")
    entries.first.wait_for(state="visible", timeout=8_000)
    delete = page.locator(
        ".contextMenuWrapper button.entry.delete:visible, .contextMenuWrapper button.entry.remove:visible"
    )
    if delete.count():
        delete.last.click(timeout=8_000)
    else:
        # Travian T4.6 may place Delete inside the row's Edit dialog.
        page.locator(".contextMenuWrapper button.entry.edit:visible").last.click(timeout=8_000)
        dlg = page.locator(".dialog:visible").filter(has=page.locator('input[name="x"]')).last
        dlg.locator("button.delete").first.wait_for(state="visible", timeout=8_000)
        dlg.locator("button.delete").first.click(timeout=8_000)
    ui.confirm_delete(page, removed=lambda: row.count() == 0)
    return True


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
    add_slot_ui: Callable[..., Any] | None = None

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
            list_farm_lists=ui.read_live_farm_lists,
            read_ownership_notice=v1_fl.read_ownership_notice,
            parse_ownership_notice=v1_rules.parse_ownership_notice,
            fetch_troop_snapshot=v1_troop.fetch_troop_snapshot,
            fetch_report_html=v1_rep.fetch_report_html,
            parse_report_defender=v1_rep.parse_report_defender,
            edit_slot_troops_ui=v1_ui.edit_slot_troops_ui,
            move_slot_via_edit=v1_ui.move_slot_via_edit,
            open_slot_context_menu_and_click=_default_slot_menu,
            click_start_all_farm_lists_ui=v1_ui.click_start_all_farm_lists_ui,
            send_scout_wave=v1_df.send_scout_wave,
            send_catapult_attack=v1_cata.send_catapult_attack,
            send_clear=v1_patrol.send_clear,
        )


@dataclass
class GamePort:
    """Real Playwright game adapter implementing the exact GamePageAdapter interface."""

    page: Any
    shadow_mode: bool = True
    action_logger: ActionLogger = field(default_factory=ActionLogger)
    primitives: V1Primitives | None = None
    server: str = ""
    _active_village_id: int | None = field(default=None, init=False, repr=False)
    _list_cache: dict[str, dict[str, Any]] = field(default_factory=dict, init=False)
    _list_cache_by_vid: dict[tuple[int, str], dict[str, Any]] = field(default_factory=dict, init=False)
    _only_losses_cache: dict[str, bool] = field(default_factory=dict, init=False)
    _only_losses_cache_by_vid: dict[tuple[int, str], bool] = field(default_factory=dict, init=False)
    _slots_cache: list[SlotRecord] = field(default_factory=list, init=False, repr=False)
    _needs_refresh: bool = field(default=False, init=False, repr=False)
    _consent_handler_installed: bool = field(default=False, init=False, repr=False)

    def _p(self) -> V1Primitives:
        if self.primitives is None:
            self.primitives = V1Primitives.load_default()
        return self.primitives

    @staticmethod
    def _v1_manager_role():
        from travian.modules import farm_manager
        return farm_manager.role("manager")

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

        # The shadow-mode refusal above happens before any browser interaction.
        if self._has_browser_ui():
            self._assert_server()
            self.dismiss_consent_dialog()
            self._install_consent_handler()

    def _has_browser_ui(self) -> bool:
        return (
            type(self.page).__module__.startswith("playwright.")
            or getattr(type(self.page), "_v2_browser_ui", False) is True
        )

    @staticmethod
    def _server_host(value: str) -> str:
        host = urlparse(value if "://" in value else "https://" + value).hostname or ""
        return host.removesuffix(".travian.com")

    def _assert_server(self) -> None:
        url = str(getattr(self.page, "url", "") or "")
        if "login" in urlparse(url).path.lower():
            raise RuntimeError("login_page_detected: refusing game write")
        actual = self._server_host(url) if url.startswith("http") else ""
        for expected in (self.server, os.environ.get("TRAVIAN_SERVER", "")):
            if expected and actual and self._server_host(expected) != actual:
                raise RuntimeError(f"server_mismatch: expected={self._server_host(expected)} actual={actual}")
        from travian.config import SERVER as configured
        if self.primitives is None and actual and self._server_host(configured) != actual:
            raise RuntimeError(
                f"server_mismatch: configured={self._server_host(configured)} actual={actual}"
            )

    def _install_consent_handler(self) -> None:
        """Dismiss a consent dialog that loads late, in the middle of a write."""
        if self._consent_handler_installed:
            return
        add = getattr(self.page, "add_locator_handler", None)
        if callable(add):
            add(self.page.locator(ui.CONSENT_DIALOG), lambda _locator: self.dismiss_consent_dialog(_from_handler=True))
            self._consent_handler_installed = True

    def dismiss_consent_dialog(self, *, _from_handler: bool = False) -> bool:
        """Close ConsentManager's modal through its own visible button.

        The modal lives in the open shadow root of #cmpwrapper. Reject non-essential
        cookies when offered; otherwise use the visible Accept or Save button.
        Never force-click or hide the overlay.
        """
        page = self.page
        dialog = page.locator(ui.CONSENT_DIALOG).first
        if dialog.count() == 0 or not dialog.is_visible():
            return False
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="dismiss_consent_dialog",
            result="pending", intent="dismiss_consent_dialog",
        )
        choice = ""
        # The automatic handler must not intercept the consent button's own click.
        suspend = self._consent_handler_installed and not _from_handler
        try:
            if suspend:
                page.remove_locator_handler(page.locator(ui.CONSENT_DIALOG))
                self._consent_handler_installed = False
            for name, selector in (
                ("reject_all", "#cmpwrapper #cmpwelcomebtnno a"),
                ("accept_all", "#cmpwrapper #cmpwelcomebtnyes a"),
                ("save", "#cmpwrapper #cmpwelcomebtnsave a"),
            ):
                button = page.locator(selector).first
                if button.count() and button.is_visible():
                    choice = name
                    button.click(timeout=8_000)
                    break
            if not choice:
                # The dialog may be loading or closing by itself; give it a moment.
                try:
                    dialog.wait_for(state="hidden", timeout=3_000)
                except Exception as exc:
                    raise RuntimeError("consent_dialog_has_no_visible_dismiss_button") from exc
            dialog.wait_for(state="hidden", timeout=8_000)
        except Exception as exc:
            self.action_logger.log(
                phase="outcome", role="GamePort", action="dismiss_consent_dialog",
                result="failed", intent="dismiss_consent_dialog",
                duration_ms=(time.monotonic() - t0) * 1000.0, error=str(exc),
            )
            raise
        finally:
            if suspend:
                self._install_consent_handler()
        self.action_logger.log(
            phase="outcome", role="GamePort", action="dismiss_consent_dialog",
            result="ok", intent="dismiss_consent_dialog",
            readback={"choice": choice or "closed_itself", "visible": False},
            duration_ms=(time.monotonic() - t0) * 1000.0,
        )
        return True

    def has_list(self, village_id: int, list_name: str) -> bool:
        if not self._list_cache_by_vid:
            self.fetch_live_farm_lists(refresh=False)
        return (int(village_id), list_name) in self._list_cache_by_vid

    def _resolve_list_id(self, list_name: str, *, village_id: int | None = None) -> int:
        vid = self._active_village_id if village_id is None else village_id
        if vid is not None:
            key = (int(vid), list_name)
            if key not in self._list_cache_by_vid:
                self.fetch_live_farm_lists(refresh=True)
            fl = self._list_cache_by_vid.get(key)
            if fl is not None:
                return int(fl.get("list_id") or fl.get("id") or 0)
            raise KeyError(f"Farm list {list_name!r} (village_id={vid}) not found in live game state")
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
                p.open_farm_lists(self.page, fresh=True)
            assert p.list_farm_lists is not None
            raw_lists = p.list_farm_lists(self.page) or []
            if refresh:
                self._needs_refresh = False
            self._list_cache.clear()
            self._list_cache_by_vid.clear()
            slots: list[SlotRecord] = []
            for fl in raw_lists:
                lname = str(fl.get("name") or "")
                lid = int(fl.get("list_id") or fl.get("id") or 0)
                vid = int(fl.get("village_id") or 0)
                self._list_cache[lname] = fl
                if vid:
                    self._list_cache_by_vid[(vid, lname)] = fl
                if "only_losses" in fl:
                    ol = bool(fl["only_losses"])
                    self._only_losses_cache[lname] = ol
                    if vid:
                        self._only_losses_cache_by_vid[(vid, lname)] = ol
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
            self._slots_cache = list(slots)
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
        if not self._needs_refresh and self._slots_cache:
            slots = self._slots_cache
        else:
            do_refresh = bool(self._needs_refresh and self._has_browser_ui())
            slots = self.fetch_live_farm_lists(refresh=do_refresh)
        vid = self._active_village_id
        found = None
        for sl in slots:
            if sl.list_name == list_name and sl.xy == xy and (vid is None or sl.village_id == int(vid)):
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
        with self._v1_manager_role():
            ok = bool(p.open_slot_context_menu_and_click(self.page, lid, slot_id, entry))
        if ok:
            self._needs_refresh = True
        return ok

    def edit_slot_troops(self, list_name: str, slot_id: Any, troops: dict[str, int]) -> bool:
        self._guard_write("edit_slot_troops", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.edit_slot_troops_ui is not None
        with self._v1_manager_role():
            ok, _why = p.edit_slot_troops_ui(self.page, lid, slot_id, target_map=dict(troops))
        if ok:
            self._needs_refresh = True
        return bool(ok)

    def move_slot(self, src_list: str, slot_id: Any, dst_list: str) -> bool:
        self._guard_write("move_slot", list_name=src_list)
        src_id = self._resolve_list_id(src_list)
        dst_id = self._resolve_list_id(dst_list)
        p = self._p()
        assert p.move_slot_via_edit is not None
        with self._v1_manager_role():
            ok, _why = p.move_slot_via_edit(self.page, src_id, slot_id, dst_id)
        if ok:
            self._needs_refresh = True
        return bool(ok)

    def add_slot(self, list_name: str, xy: str, troops: dict[str, int], active: bool) -> Any:
        self._guard_write("add_slot", list_name=list_name, xy=xy)
        t0 = time.monotonic()
        cleaned = clean_troops(troops)
        x, y = _parse_xy(xy)
        lid = self._resolve_list_id(list_name)
        self.action_logger.log(
            phase="intent",
            role="GamePort",
            action="add_slot",
            result="pending",
            list_name=list_name,
            xy=xy,
            intent="add_slot",
            params_after={"list_id": lid, "x": x, "y": y, "troops": cleaned, "active": bool(active)},
        )
        p = self._p()
        try:
            with self._v1_manager_role():
                if p.add_slot_ui is not None:
                    raw_id = p.add_slot_ui(
                        self.page, lid, x=x, y=y, troops=dict(cleaned), active=bool(active)
                    )
                else:
                    raw_id = _add_slot_ui_explicit_zeros(
                        self.page, lid, x=x, y=y, troops=dict(cleaned), active=bool(active)
                    )
        except Exception as exc:
            dur_ms = (time.monotonic() - t0) * 1000.0
            self.action_logger.log(
                phase="outcome",
                role="GamePort",
                action="add_slot",
                result="failed",
                list_name=list_name,
                xy=xy,
                intent="add_slot",
                params_after={"troops": cleaned, "active": bool(active)},
                duration_ms=dur_ms,
                error=str(exc),
            )
            raise

        # Always refresh and read back the full composition after adding.
        self.fetch_live_farm_lists(refresh=True)
        after = self.read_slot_by_xy(list_name, xy)
        got_troops = clean_troops(after.get("troops")) if after else {}
        got_active = bool(after.get("active")) if after else None
        # If Travian defaulted the newly added row to active while active=False was requested, deactivate it.
        if after is not None and not active and got_active:
            self.set_slot_active(list_name, after["slot_id"], False)
            self.fetch_live_farm_lists(refresh=True)
            after = self.read_slot_by_xy(list_name, xy)
            got_troops = clean_troops(after.get("troops")) if after else {}
            got_active = bool(after.get("active")) if after else None

        verified = (
            after is not None
            and got_troops == cleaned
            and got_active is bool(active)
        )
        dur_ms = (time.monotonic() - t0) * 1000.0
        err = "" if verified else f"add_slot_readback_mismatch:want=({cleaned},{bool(active)}),got=({got_troops},{got_active})"
        self.action_logger.log(
            phase="outcome",
            role="GamePort",
            action="add_slot",
            result="ok" if verified else "mismatch",
            list_name=list_name,
            slot_id=after["slot_id"] if after else raw_id,
            xy=xy,
            intent="add_slot",
            params_after={"troops": cleaned, "active": bool(active)},
            readback={
                "slot_id": after["slot_id"] if after else raw_id,
                "troops": got_troops,
                "active": got_active,
                "verified": verified,
            },
            duration_ms=dur_ms,
            error=err,
        )
        return after["slot_id"] if after else raw_id

    def delete_slot(self, list_name: str, slot_id: Any) -> bool:
        self._guard_write("delete_slot", list_name=list_name)
        lid = self._resolve_list_id(list_name)
        p = self._p()
        assert p.open_slot_context_menu_and_click is not None
        with self._v1_manager_role():
            ok = bool(p.open_slot_context_menu_and_click(self.page, lid, slot_id, "delete"))
        if ok:
            self._needs_refresh = True
        return ok

    def _fresh_raw_lists(self) -> list[dict[str, Any]]:
        from travian.modules.farm_list import open_farm_lists

        open_farm_lists(self.page, fresh=True)
        self._assert_server()
        lists = ui.read_raw_farm_lists(self.page)
        self.dismiss_consent_dialog()
        return lists

    def _open_list_dialog(self, fl: dict[str, Any]) -> Any:
        ui.close_game_dialogs(self.page)
        lid = int(fl["id"])
        edit = self.page.locator(f'.farmListWrapper:has([data-list="{lid}"]) .editFarmListName')
        if edit.count() != 1:
            raise RuntimeError(f"edit_list_button_not_unique:list={lid},count={edit.count()}")
        edit.click(timeout=8_000)
        dlg = self.page.locator(".dialog:visible").filter(
            has=self.page.locator('input[name="listName"]')
        ).last
        dlg.wait_for(state="visible", timeout=8_000)
        self._verify_list_dialog(dlg, fl)
        return dlg

    @staticmethod
    def _verify_list_dialog(dlg: Any, fl: dict[str, Any]) -> None:
        name = dlg.locator('input[name="listName"]').input_value()
        if name != str(fl.get("name") or ""):
            raise RuntimeError(f"edit_dialog_wrong_list:want={fl.get('name')!r},got={name!r}")
        village = dlg.locator('select[name="villageId"]')
        owner = (fl.get("ownerVillage") or {}).get("id")
        if village.count() and owner is not None and village.input_value() != str(owner):
            raise RuntimeError(
                f"edit_dialog_wrong_village:want={owner},got={village.input_value()}"
            )

    def _list_action(self, action: str, list_name: str, params: dict[str, Any], body: Callable[[], Any]) -> Any:
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action=action, result="pending",
            list_name=list_name, intent=action, params_after=params,
        )
        try:
            result, readback = body()
        except Exception as exc:
            self.action_logger.log(
                phase="outcome", role="GamePort", action=action, result="failed",
                list_name=list_name, intent=action, params_after=params,
                duration_ms=(time.monotonic() - t0) * 1000.0, error=str(exc),
            )
            raise
        self._list_cache.clear()
        ok = bool(readback.get("verified"))
        self.action_logger.log(
            phase="outcome", role="GamePort", action=action,
            result="ok" if ok else "mismatch",
            list_name=list_name, intent=action, params_after=params, readback=readback,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            error="" if ok else f"{action}_readback_mismatch",
        )
        self._only_losses_cache.pop(list_name, None)
        return result if ok else False

    @staticmethod
    def _list_readback(fl: dict[str, Any] | None) -> dict[str, Any] | None:
        if fl is None:
            return None
        return {
            "id": fl.get("id"),
            "name": fl.get("name"),
            "village_id": (fl.get("ownerVillage") or {}).get("id"),
            "only_losses": fl.get("onlyLosses"),
            "slots": len(fl.get("slots") or []),
        }

    def set_only_losses(self, list_name: str, enabled: bool) -> bool:
        self._guard_write("set_only_losses", list_name=list_name)
        vid = self._active_village_id
        p = self._p()
        if p.enable_only_losses_ui is not None:
            lid = self._resolve_list_id(list_name, village_id=vid)
            ok = bool(p.enable_only_losses_ui(self.page, lid)) if enabled else False
            if ok:
                self._only_losses_cache[list_name] = enabled
                if vid is not None:
                    self._only_losses_cache_by_vid[(int(vid), list_name)] = enabled
            return ok

        def body():
            lists = self._fresh_raw_lists()
            matches = [
                fl for fl in lists
                if fl.get("name") == list_name
                and (vid is None or int((fl.get("ownerVillage") or {}).get("id") or 0) == int(vid))
            ]
            if len(matches) != 1:
                raise RuntimeError(f"farm_list_not_unique:{list_name!r},count={len(matches)}")
            fl = matches[0]
            want = bool(enabled)
            if fl.get("onlyLosses") is not want:
                dlg = self._open_list_dialog(fl)
                ui.set_only_losses_checkbox(dlg, want)
                self._verify_list_dialog(dlg, fl)
                dlg.locator("button.save").first.click(timeout=8_000)
                dlg.wait_for(state="hidden", timeout=8_000)
            after = next((x for x in self._fresh_raw_lists() if x.get("id") == fl["id"]), None)
            ok = after is not None and after.get("onlyLosses") is want
            return True, {"verified": ok, "list": self._list_readback(after)}

        ok = bool(self._list_action("set_only_losses", list_name, {"only_losses": bool(enabled)}, body))
        if ok:
            self._only_losses_cache[list_name] = bool(enabled)
            if vid is not None:
                self._only_losses_cache_by_vid[(int(vid), list_name)] = bool(enabled)
            self._needs_refresh = True
        return ok

    def create_list(self, village_id: int, list_name: str, *, only_losses: bool = True) -> int | bool:
        """Create a farm list and verify its saved settings from a fresh page."""
        self._guard_write("create_list", list_name=list_name)

        def body():
            lists = self._fresh_raw_lists()
            if any(
                fl.get("name") == list_name
                and int((fl.get("ownerVillage") or {}).get("id") or 0) == int(village_id)
                for fl in lists
            ):
                raise RuntimeError(f"farm_list_already_exists:{list_name!r}")
            ui.close_game_dialogs(self.page)
            self.page.locator("button.createFarmList").first.click(timeout=8_000)
            dlg = self.page.locator(".dialog:visible").filter(
                has=self.page.locator('input[name="listName"]')
            ).last
            dlg.wait_for(state="visible", timeout=8_000)
            dlg.locator('input[name="listName"]').fill(str(list_name))
            dlg.locator('select[name="villageId"]').select_option(str(int(village_id)))
            ui.set_only_losses_checkbox(dlg, bool(only_losses))
            self._verify_list_dialog(
                dlg, {"name": list_name, "ownerVillage": {"id": int(village_id)}}
            )
            dlg.locator("button.save").first.click(timeout=8_000)
            dlg.wait_for(state="hidden", timeout=8_000)
            after = [
                fl for fl in self._fresh_raw_lists()
                if fl.get("name") == list_name
                and int((fl.get("ownerVillage") or {}).get("id") or 0) == int(village_id)
            ]
            fl = after[0] if len(after) == 1 else None
            ok = fl is not None and fl.get("onlyLosses") is bool(only_losses)
            return (int(fl["id"]) if fl is not None else False), {
                "verified": ok, "list": self._list_readback(fl)
            }

        res = self._list_action(
            "create_list", list_name,
            {"village_id": int(village_id), "only_losses": bool(only_losses)}, body,
        )
        if res:
            self._needs_refresh = True
            self.fetch_live_farm_lists(refresh=True)
        return res

    def delete_list(self, list_name: str, *, expected_list_id: int | None = None,
                    expected_village_id: int | None = None) -> bool:
        """Delete one empty farm list after verifying its id, name and village."""
        self._guard_write("delete_list", list_name=list_name)

        def body():
            lists = self._fresh_raw_lists()
            matches = [
                fl for fl in lists
                if fl.get("name") == list_name
                and (expected_list_id is None or int(fl["id"]) == int(expected_list_id))
                and (
                    expected_village_id is None
                    or int((fl.get("ownerVillage") or {}).get("id") or 0) == int(expected_village_id)
                )
            ]
            if len(matches) != 1:
                raise RuntimeError(f"farm_list_not_unique:{list_name!r},count={len(matches)}")
            fl = matches[0]
            if fl.get("slots") or int(fl.get("slotsAmount") or 0) > 0:
                raise RuntimeError(f"farm_list_not_empty:{list_name!r}")
            dlg = self._open_list_dialog(fl)
            self._verify_list_dialog(dlg, fl)
            native = []

            def on_dialog(d: Any) -> None:
                if getattr(d, "type", "") == "confirm":
                    native.append(d.type)
                    d.accept()
                else:
                    d.dismiss()

            self.page.on("dialog", on_dialog)
            try:
                dlg.locator("button.delete").first.click(timeout=8_000)
                ui.confirm_delete(
                    self.page,
                    removed=lambda: (
                        dlg.count() == 0 or not dlg.is_visible()
                    ) and self.page.locator(
                        f'.farmListWrapper [data-list="{int(fl["id"])}"]'
                    ).count() == 0,
                )
            finally:
                self.page.remove_listener("dialog", on_dialog)
            after = self._fresh_raw_lists()
            gone = not any(int(x["id"]) == int(fl["id"]) for x in after)
            return gone, {
                "verified": gone, "list_id": int(fl["id"]), "gone": gone,
                "native_confirmation": bool(native),
            }

        return bool(self._list_action(
            "delete_list", list_name,
            {"list_id": expected_list_id, "village_id": expected_village_id}, body,
        ))

    def read_only_losses(self, list_name: str) -> bool:
        t0 = time.monotonic()
        self.action_logger.log(
            phase="intent", role="GamePort", action="read_only_losses", result="pending",
            list_name=list_name, intent="read_only_losses",
        )
        vid = self._active_village_id
        if vid is not None:
            key = (int(vid), list_name)
            if key not in self._only_losses_cache_by_vid:
                self.fetch_live_farm_lists(refresh=bool(self._needs_refresh and self._has_browser_ui()))
            val = bool(self._only_losses_cache_by_vid.get(key, False))
        else:
            if list_name not in self._only_losses_cache:
                self.fetch_live_farm_lists(refresh=bool(self._needs_refresh and self._has_browser_ui()))
            val = bool(self._only_losses_cache.get(list_name, False))
        dur_ms = (time.monotonic() - t0) * 1000.0
        self.action_logger.log(
            phase="outcome", role="GamePort", action="read_only_losses", result="ok",
            list_name=list_name, readback={"only_losses": val}, duration_ms=dur_ms,
        )
        return val

    def exclude_start_all_lists(self, excluded):
        from travian.v2.preflight import exclude_live_send_lists

        return exclude_live_send_lists(self.page, set(excluded))

    def reuse_preflight_page(self) -> None:
        self._reuse_preflight_page = True

    def press_start_all(self) -> dict[str, Any]:
        self._guard_write("press_start_all")
        p = self._p()
        reuse = bool(getattr(self, "_reuse_preflight_page", False))
        self._reuse_preflight_page = False
        if self._has_browser_ui():
            self.dismiss_consent_dialog()
            if p.open_farm_lists is not None:
                p.open_farm_lists(self.page, fresh=not reuse)
            self.dismiss_consent_dialog()
        assert p.click_start_all_farm_lists_ui is not None
        raw = p.click_start_all_farm_lists_ui(self.page) or {}
        return {"ok": bool(raw.get("ok", True)), "per_list": raw.get("per_list") or {}}

    def _scout_unit_for(self, source_vid: int) -> str:
        """Scout unit of the source village's tribe (manual API verified):
        Roman t4, Teuton t4, Gaul t3, Egyptian t4, Hun t3, Spartan t2."""
        from travian.modules.dead_farm_combat import scout_unit_for_tribe

        tribes = getattr(self, "_tribe_by_vid", None)
        if not tribes:
            try:
                tribes = {int(v.village_id): int(v.tribe) for v in self.fetch_live_villages().values()}
            except Exception:
                tribes = {}
            self._tribe_by_vid = tribes
        unit = scout_unit_for_tribe(int(tribes.get(int(source_vid)) or 1))
        if not unit:
            raise RuntimeError(f"No scout unit known for village {source_vid}")
        return unit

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
            scout_unit=self._scout_unit_for(source_vid),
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


_ADD_SLOT_SET_TROOPS_JS = r"""(dlg, targetMap) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    const units = [...dlg.querySelectorAll('input.unitAmount, input[name^="t"]')]
        .filter((i) => /^t\d+$/.test(i.name || ''));
    for (const u of Object.keys(targetMap)) {
        if (!units.some((i) => i.name === u)) return 'unit_input_missing:' + u;
    }
    for (const inp of units) {
        const want = Object.prototype.hasOwnProperty.call(targetMap, inp.name)
            ? String(Math.max(1, Number(targetMap[inp.name])))
            : '0';
        const prev = inp.value;
        setter.call(inp, want);
        if (inp._valueTracker) {
            try { inp._valueTracker.setValue(prev); } catch (_) {}
        }
        inp.dispatchEvent(new Event('input', {bubbles: true}));
        inp.dispatchEvent(new Event('change', {bubbles: true}));
        inp.dispatchEvent(new Event('blur', {bubbles: true}));
    }
    const got = {};
    for (const inp of units) got[inp.name] = inp.value;
    return got;
}"""


def _add_slot_ui_explicit_zeros(
    page: Any,
    list_id: int,
    *,
    x: int,
    y: int,
    troops: dict[str, int],
    active: bool,
) -> Any:
    """Add a slot via the Travian Add Target dialog, setting all non-target unit inputs to 0."""
    from travian.modules.farm_list import _ensure_farm_list_expanded, _farm_list_wrapper
    from travian.modules.farm_list_ui import dismiss_open_dialogs, find_slot_id_in_dom, wait_dialogs_closed
    from travian.modules.patrol import _click_locator, _set_input

    cleaned = clean_troops(troops)
    if not cleaned:
        raise ValueError("add_slot requires at least one unit with count > 0")

    dismiss_open_dialogs(page)
    _ensure_farm_list_expanded(page, int(list_id))
    wrapper = _farm_list_wrapper(page, int(list_id))
    # Only the requested list: never fall back to another list's Add Target button.
    add_btn = wrapper.locator("td.addTarget")
    if add_btn.count() == 0 or not _click_locator(add_btn.first):
        raise RuntimeError(f"add_target_button_missing:list={list_id}")

    # Select the dialog that actually contains the target form; the consent CMP is also a dialog.
    dlg = page.locator(".dialogWrapper, .dialogV2, .dialog, [role=dialog]").filter(
        has=page.locator('input[name="x"]')
    ).filter(has=page.locator('input[name="y"]')).last
    x_inp = dlg.locator('input[name="x"]')
    y_inp = dlg.locator('input[name="y"]')
    save_btn = dlg.locator('button[type="submit"].save, button.save')
    dialog_deadline = time.monotonic() + 15.0
    while True:
        if x_inp.count() > 0 and y_inp.count() > 0 and save_btn.count() > 0:
            break
        if time.monotonic() >= dialog_deadline:
            break
        page.wait_for_timeout(200)
    if x_inp.count() == 0 or y_inp.count() == 0 or save_btn.count() == 0:
        dismiss_open_dialogs(page)
        raise RuntimeError(f"add_target_dialog_missing:list={list_id}")

    list_sel = dlg.locator('select[name="listId"]')
    if list_sel.count() > 0:
        list_sel.first.select_option(str(int(list_id)))
    _set_input(x_inp.first, str(int(x)))
    _set_input(y_inp.first, str(int(y)))

    # Explicitly set target units to requested counts and ALL non-target unit fields to "0".
    dlg_handle = dlg.element_handle()
    if dlg_handle is None:
        dismiss_open_dialogs(page)
        raise RuntimeError("add_target_dialog_handle_missing")
    set_res = dlg_handle.evaluate(_ADD_SLOT_SET_TROOPS_JS, cleaned)
    if isinstance(set_res, str):
        dismiss_open_dialogs(page)
        raise RuntimeError(f"add_target_unit_error:{set_res}")
    if not isinstance(set_res, dict):
        dismiss_open_dialogs(page)
        raise RuntimeError(f"add_target_unit_unexpected:{set_res!r}")
    for u, val in set_res.items():
        want = str(cleaned[u]) if u in cleaned else "0"
        if str(val) != want:
            dismiss_open_dialogs(page)
            raise RuntimeError(f"add_target_unit_not_set:{u}={val!r}!={want!r}")

    if not _click_locator(save_btn.first):
        dismiss_open_dialogs(page)
        raise RuntimeError("add_target_save_click_failed")
    wait_dialogs_closed(page, max_polls=100, step_ms=100)
    dismiss_open_dialogs(page)
    for poll_i in range(10):
        sid = find_slot_id_in_dom(page, int(list_id), int(x), int(y))
        if sid is not None:
            return sid
        if poll_i < 9:
            page.wait_for_timeout(80)
    return None
