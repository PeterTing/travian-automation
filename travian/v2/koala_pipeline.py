"""Discovery-pipeline integration for fortified KOALA targets."""
from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from travian.v2.koala import (
    KOALA_ADMITTED,
    KOALA_HELD,
    KOALA_HOLD_LIST,
    KOALA_MIN_EFFICIENCY,
    UnknownDefenders,
    available_troops,
    evaluate_efficiency,
    is_lossless,
    scout_cycle_loot,
    solve_koala,
)
from travian.v2.rules import (
    DISABLED_VILLAGES,
    MAX_LIST_ROWS,
    classify_slot_is_oasis,
    is_asi,
    is_holding_list_name,
    is_koala,
)


def _ok(res: Any) -> bool:
    return bool(res is not None and res.ok)


def _clean(troops: dict | None) -> dict[str, int]:
    return {str(u): int(n) for u, n in (troops or {}).items() if int(n or 0) > 0}


class KoalaPipelineMixin:
    def _send_defense_confirmation(self, xy, village, villages, tgt, now, report) -> bool:
        """Send one defense scout for confirmation; bypass normal 24h rescout cooldown."""
        from travian.modules.dead_farm_combat import scout_unit_for_tribe

        source = self._scout_source(village, tgt, villages, min_scouts=1)
        if source is None:
            report.errors.append(f"no_scout_village_available:{xy}")
            return False
        unit = scout_unit_for_tribe(source.tribe) or ""
        res = self._safe(report, f"confirm defense {xy}", lambda: self.gateway.send_scout(
            "DiscoveryScouter", source_village=source, target=tgt, mode="defense",
        ))
        if not _ok(res):
            return False
        if unit and unit in source.home_troops:
            source.home_troops[unit] = max(0, int(source.home_troops[unit]) - 1)
        rec = self.scouter.records.get(xy) or self.scouter.enqueue_candidate(xy)
        rec.in_flight_def_until = now + self.scouter.inflight_s
        rec.last_def_scout_at = now
        rec.dispatch_count_def += 1
        report.scouts_sent += 1
        return True

    def _koala_defense(self, xy, d, village, latest) -> dict[str, Any]:
        m = latest.get(xy) or {}
        defenders = _clean(d.get("defenders") or {})
        # Use total player populations from the map for the combat model's morale penalty.
        own = next(
            (v for v in latest.values()
             if int(v.get("x") or 0) == int(village.x) and int(v.get("y") or 0) == int(village.y)),
            None,
        )
        attacker_pop = defender_pop = 100.0
        own_player = int((own or {}).get("player_id") or 0)
        target_player = int(m.get("player_id") or 0)
        if own_player and target_player:
            attacker_pop = float(sum(
                int(v.get("population") or 0) for v in latest.values()
                if int(v.get("player_id") or 0) == own_player
            )) or 100.0
            defender_pop = float(sum(
                int(v.get("population") or 0) for v in latest.values()
                if int(v.get("player_id") or 0) == target_player
            )) or 100.0
        return {
            "defender_tribe": int(m.get("tribe_id") or 1),
            "wall": int(d.get("wall") or 0),
            "residence": int(d.get("residence") or 0),
            "palace": int(d.get("palace") or 0),
            "command_center": int(d.get("command_center") or 0),
            "has_defenders": bool(d.get("has_defenders") or defenders),
            "defenders": defenders,
            "attacker_pop": attacker_pop,
            "defender_pop": defender_pop if defender_pop > 0 else 100.0,
        }

    def _koala_set_defense(self, xy, info, d, village, latest, resources=None) -> None:
        defense = self._koala_defense(xy, d, village, latest)
        old = info.get("koala")
        if old is None:
            info["koala"] = {
                "defense": defense,
                "resources": resources,
                "troops": {},
                "dirty": True,
                "revision": 1,
            }
        else:
            # Only combat-relevant changes trigger recalculation.
            keys = ("defender_tribe", "wall", "residence", "palace", "command_center", "has_defenders", "defenders")
            changed = any(old["defense"].get(k) != defense.get(k) for k in keys)
            old["defense"] = defense
            if resources is not None and resources != old.get("resources"):
                old["resources"] = resources
                if info.get("bucket") == KOALA_HELD:
                    old["dirty"] = True
            if changed:
                old["dirty"] = True
                old["revision"] = int(old.get("revision") or 0) + 1
        if info.get("bucket") not in (KOALA_ADMITTED, KOALA_HELD):
            info["bucket"] = KOALA_HELD

    def _koala_park(self, xy, info, village, tgt, slots, report, reason: str, details: dict | None = None) -> bool:
        k = info["koala"]
        d = k["defense"]
        row = self._find_row(self._refresh_slots(slots), xy, int(village.village_id))
        parked = True
        if row is not None:
            safe_park = (
                not row.active
                and (
                    is_holding_list_name(row.list_name)
                    or row.list_name == KOALA_HOLD_LIST
                )
            )
            if not safe_park:
                parked = False
                if self._ensure("ListOrganizer", village, KOALA_HOLD_LIST):
                    mv = self._safe(report, f"koala hold {xy}", lambda: self.gateway.atomic_move_slot(
                        "ListOrganizer", src_list=row.list_name, dst_list=KOALA_HOLD_LIST, xy=xy,
                        village=village, target=tgt, require_inactive=True, reason=reason,
                    ))
                    parked = _ok(mv)
                if not parked and row.active:
                    self._safe(report, f"koala deactivate {xy}", lambda: self.gateway.set_slot_active(
                        "ListOrganizer", list_name=row.list_name, xy=xy, active=False,
                        village=village, target=tgt, reason=reason,
                    ))
        previous = (self.state.get("koala_held") or {}).get(xy) or {}
        held = {
            "village_id": int(village.village_id),
            "wall": d.get("wall", 0),
            "residence": d.get("residence", 0),
            "palace": d.get("palace", 0),
            "defenders": dict(d.get("defenders") or {}),
            "recorded_at": previous.get("recorded_at", self._koala_now) if previous.get("reason") == reason else self._koala_now,
            "reason": reason,
        }
        if details:
            held.update(details)
        self.state.setdefault("koala_held", {})[xy] = held
        info["bucket"] = KOALA_HELD
        rec = self.scouter.records.get(xy)
        if rec is not None:
            rec.bucket = KOALA_HELD
        entry = self.observation.entries.get(xy)
        if entry is not None:
            entry.classified = True
        report.routed[xy] = KOALA_HELD
        k["park_pending"] = not parked
        return parked

    def _koala_evaluate(self, xy, info, villages, slots, latest, targets, now, report) -> None:
        from travian.v2.discovery_pipeline import _torus

        self._koala_now = now
        k = info["koala"]
        vid = int(info.get("village_id") or 0)
        village = villages.get(vid)
        if village is None or vid in DISABLED_VILLAGES:
            return
        current = self._refresh_slots(slots)
        row = self._find_row(current, xy, vid)
        if row is None:
            return
        tgt = self._target_record(xy, latest.get(xy), targets)
        if is_asi(tgt):
            self._koala_park(xy, info, village, tgt, current, report, "asi_forbidden")
            return
        if k.get("waiting_scout"):
            self._koala_park(xy, info, village, tgt, current, report, "koala_loss_waiting_for_defense_scout")
            k["dirty"] = False
            return

        d = k["defense"]
        avail = available_troops(village, home_only=True)
        reserved = self._koala_reserved.get(vid, {})
        avail = {u: max(0, n - int(reserved.get(u, 0))) for u, n in avail.items()}
        try:
            candidates = solve_koala(int(village.tribe), avail, d)
        except UnknownDefenders as exc:
            k["dirty"] = False
            k["retry"] = False
            self._koala_park(xy, info, village, tgt, current, report, "koala_unknown_defenders", {"detail": str(exc)})
            return
        if not candidates:
            k["dirty"] = False
            k["retry"] = True
            k.pop("troops", None)
            k["troops"] = {}
            self._koala_park(xy, info, village, tgt, current, report, "koala_insufficient_troops_for_lossless_raid")
            return

        troops = dict(candidates[0])
        # Dynamic upsizing is preserved when recalculation keeps the same unit types.
        existing = _clean(row.troops)
        if info.get("bucket") == KOALA_ADMITTED and set(existing) == set(troops):
            merged = {u: max(n, existing.get(u, 0)) for u, n in troops.items()}
            if all(merged[u] <= avail.get(u, 0) for u in merged):
                troops = merged
        # The admission efficiency always uses the minimum lossless force.
        minimum = dict(candidates[0])
        resources = k.get("resources")
        if resources is None and tgt.lootable:
            loot = scout_cycle_loot(float(tgt.lootable), 0, int(village.tribe))
        else:
            loot = scout_cycle_loot(resources, float(tgt.cranny or 0), int(village.tribe))
        tx, ty = map(int, xy.split("|"))
        dist = _torus(int(village.x), int(village.y), tx, ty, self.params.map_radius)
        ev = evaluate_efficiency(village, dist, minimum, loot)
        k.update({
            "minimum": minimum,
            "efficiency": ev["efficiency"],
            "round_trip_hours": ev["round_trip_hours"],
            "loot": loot,
            "band": ev["band"],
            "evaluated_at": now,
        })
        details = {
            "troops": minimum,
            "efficiency": round(ev["efficiency"], 4),
            "threshold": KOALA_MIN_EFFICIENCY,
        }
        if ev["efficiency"] < KOALA_MIN_EFFICIENCY:
            k["dirty"] = False
            k["retry"] = False
            self._koala_park(xy, info, village, tgt, current, report, "koala_efficiency_below_list_threshold", details)
            return

        # Choose a destination list without mixing active and inactive rows.
        base = ev["list_name"]
        dst = None
        activate = True
        for ci in range(1, 20):
            name = base if ci == 1 else f"{base}-{ci}"
            members = [
                s for s in current
                if s.village_id == vid and s.list_name == name and s.xy != xy
            ]
            if len(members) >= MAX_LIST_ROWS:
                continue
            if members and not any(s.active for s in members):
                tail = f"{base}-tail"
                tail_members = [s for s in current if s.village_id == vid and s.list_name == tail and s.xy != xy]
                if len(tail_members) < MAX_LIST_ROWS and not any(s.active for s in tail_members):
                    dst, activate = tail, False
                    break
                continue
            if any(not s.active for s in members):
                continue
            dst, activate = name, True
            break
        if dst is None:
            k["dirty"] = True
            self._koala_park(xy, info, village, tgt, current, report, "koala_no_available_efficiency_list", details)
            return

        def fail(reason: str) -> None:
            k["dirty"] = True
            self._koala_park(xy, info, village, tgt, current, report, reason, details)

        if not self._ensure("ListOrganizer", village, dst):
            fail("koala_cannot_create_efficiency_list")
            return

        # Register the new floor before writing, so the gateway accepts the recalculated force.
        k["troops"] = dict(minimum)
        self.sync_koala_gateway()

        from travian.v2.write_gateway import _role_owns_list

        # Move an active row out first only if its current troops are unsafe.
        if row.active and not is_lossless(int(village.tribe), existing, d):
            if row.list_name != dst:
                mv = self._safe(report, f"koala move {xy}", lambda: self.gateway.atomic_move_slot(
                    "ListOrganizer", src_list=row.list_name, dst_list=dst, xy=xy,
                    village=village, target=tgt, require_inactive=True, reason="koala_lossless_recalculate",
                ))
                if not _ok(mv):
                    fail("koala_move_failed")
                    return
                row = self._find_row(self._refresh_slots(current), xy, vid)
            if row is None:
                k["dirty"] = True
                return

        if row.active and row.list_name == dst and activate:
            pass
        elif row.list_name != dst and not _role_owns_list("ListOrganizer", row.list_name, "edit_slot_troops"):
            mv = self._safe(report, f"koala move {xy}", lambda: self.gateway.atomic_move_slot(
                "ListOrganizer", src_list=row.list_name, dst_list=dst, xy=xy,
                village=village, target=tgt, require_inactive=True, reason="koala_lossless_to_efficiency",
            ))
            if not _ok(mv):
                fail("koala_move_failed")
                return
            row = self._find_row(self._refresh_slots(current), xy, vid)
            if row is None:
                k["dirty"] = True
                return

        if _clean(row.troops) != troops:
            ed = self._safe(report, f"koala troops {xy}", lambda: self.gateway.edit_slot_troops(
                "ListOrganizer", list_name=row.list_name, xy=xy, troops=troops,
                village=village, target=tgt, reason="koala_lossless_troops",
            ))
            if not _ok(ed):
                fail("koala_troop_edit_failed")
                return

        if row.list_name != dst:
            mv = self._safe(report, f"koala move {xy}", lambda: self.gateway.atomic_move_slot(
                "ListOrganizer", src_list=row.list_name, dst_list=dst, xy=xy,
                village=village, target=tgt, require_inactive=True, reason="koala_lossless_to_efficiency",
            ))
            if not _ok(mv):
                fail("koala_move_failed")
                return

        after = self._find_row(self._refresh_slots(current), xy, vid)
        want_active = activate
        if after is not None and bool(after.active) != want_active:
            self.gateway._koala_admitting = f"{vid}:{xy}"
            try:
                act = self._safe(report, f"koala activate {xy}", lambda: self.gateway.set_slot_active(
                    "ListOrganizer", list_name=dst, xy=xy, active=want_active,
                    village=village, target=tgt, reason="koala_lossless_activate",
                ))
            finally:
                self.gateway._koala_admitting = None
            if not _ok(act):
                fail("koala_activation_failed")
                return

        k["dirty"] = False
        k["retry"] = False
        k["admitted_at"] = k.get("admitted_at") or now
        k["ack_icon"] = int(after.icon or 0) if after is not None and after.icon in (2, 3) else 0
        info["bucket"] = KOALA_ADMITTED
        self.state.setdefault("koala_held", {}).pop(xy, None)
        rec = self.scouter.records.get(xy)
        if rec is not None:
            rec.bucket = dst
        entry = self.observation.entries.get(xy)
        if entry is not None:
            entry.classified = True
        report.routed[xy] = dst
        vr = self._koala_reserved.setdefault(vid, {})
        for u, n in troops.items():
            vr[u] = vr.get(u, 0) + int(n)
        self.sync_koala_gateway()

    def koala_plans(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for xy, info in self._targets().items():
            k = info.get("koala")
            if not k or info.get("bucket") == "removed_conquered":
                continue
            vid = int(info.get("village_id") or 0)
            out[f"{vid}:{xy}"] = {
                "village_id": vid,
                "xy": xy,
                "admitted": info.get("bucket") == KOALA_ADMITTED,
                "blocked": info.get("bucket") == KOALA_HELD,
                "minimum": dict(k.get("minimum") or k.get("troops") or {}),
                "defense": dict(k.get("defense") or {}),
                "loot": float(k.get("loot") or 0),
                "resources": k.get("resources"),
                "ack_icon": int(k.get("ack_icon") or 0),
            }
        return out

    def sync_koala_gateway(self) -> None:
        plans = self.koala_plans()
        # A row being evaluated writes its troops before it becomes admitted.
        for xy, info in self._targets().items():
            k = info.get("koala") or {}
            key = f"{int(info.get('village_id') or 0)}:{xy}"
            if key in plans and k.get("minimum"):
                plans[key]["minimum"] = dict(k["minimum"])
        try:
            self.gateway.koala_plans = plans
        except AttributeError:
            pass

    def bind_koala_organizer(self, organizer) -> None:
        self.sync_koala_gateway()
        organizer.koala_plans = self.koala_plans()

    # ------------------------------------------------------------ report intake
    def _koala_scout_report(self, rep, info, villages, slots, latest, targets, now, report) -> bool:
        """Handle a later scout report for an existing KOALA target. Return True if consumed."""
        k = info.get("koala")
        if not k:
            return False
        xy = str(rep.get("xy"))
        at = float(rep.get("at") or 0.0)
        if k.get("waiting_scout"):
            sent = k.get("scout_sent_at")
            if sent is None or at < float(sent):
                return True
        if rep.get("scout_died"):
            if k.get("waiting_scout"):
                self._record_koala_loss(xy, info, f"scout:{rep.get('id')}", at, "scout", {})
                # Retry the confirmation scout on a later cycle.
                k["scout_sent_at"] = None
                k["retry_scout_at"] = now + 3600.0
                return True
            if rep.get("mode") == "defense":
                self._record_koala_loss(xy, info, f"scout:{rep.get('id')}", at, "scout", {})
                self._koala_start_loss(xy, info, now)
            return True

        vid = int(info.get("village_id") or 0)
        village = villages.get(vid)
        if village is None:
            return True
        if rep.get("mode") == "defense":
            self._koala_set_defense(xy, info, rep, village, latest)
            if k.get("waiting_scout"):
                k["waiting_scout"] = False
                k["scout_sent_at"] = None
                k["dirty"] = True
                k["confirmed_at"] = now
            if rep.get("both") and rep.get("resource_total") is not None:
                self._koala_set_defense(xy, info, rep, village, latest, resources=rep.get("resource_total"))
        elif rep.get("max_res") is not None:
            k["resources"] = rep.get("max_res")
            if info.get("bucket") == KOALA_HELD:
                k["dirty"] = True
        return True

    def _record_koala_loss(self, xy, info, rid: str, at: float, kind: str, losses: dict) -> None:
        events = self.state.setdefault("koala_losses", [])
        if any(e.get("id") == rid and e.get("xy") == xy for e in events):
            return
        events.append({
            "id": rid,
            "xy": xy,
            "village_id": int(info.get("village_id") or 0),
            "at": float(at),
            "kind": kind,
            "losses": dict(losses or {}),
        })
        self.state["koala_losses"] = events[-2000:]

    def _koala_start_loss(self, xy, info, now) -> None:
        k = info["koala"]
        if not k.get("waiting_scout"):
            k["waiting_scout"] = True
            k["loss_at"] = now
            k["scout_sent_at"] = None
            k["retry_scout_at"] = now
        k["dirty"] = True

    def _koala_adopt_existing(self, villages, slots, latest, targets, oasis_meta, now) -> None:
        """Migrate old held targets and adopt existing fortified KOALA farm rows with scout data."""
        from travian.v2.discovery_pipeline import DEMOLISH_LIST, PENDING_LIST, _ro

        known = self._targets()
        for xy, info in list(known.items()):
            if info.get("koala") or info.get("bucket") == "removed_conquered":
                continue
            held = (self.state.get("koala_held") or {}).get(xy)
            if info.get("bucket") not in (KOALA_HELD, DEMOLISH_LIST):
                continue
            tgt = self._target_record(xy, latest.get(xy), targets)
            if not is_koala(tgt) and not held:
                continue
            village = villages.get(int(info.get("village_id") or 0))
            if village is None:
                continue
            d = dict(info.get("defense") or {})
            if held:
                for f in ("wall", "residence", "palace"):
                    d.setdefault(f, held.get(f, 0))
            else:
                for f in ("wall", "residence", "palace"):
                    d.setdefault(f, info.get(f, 0))
            if any(int(d.get(f) or 0) > 0 for f in ("wall", "residence", "palace")):
                res = (info.get("resources") or {})
                resources = res.get("resource_total", res.get("max_res"))
                self._koala_set_defense(xy, info, d, village, latest, resources=resources)
                info["bucket"] = KOALA_HELD

        if not self.db_path.exists():
            return
        candidates = []
        for s in slots:
            if s.village_id not in villages or s.village_id in DISABLED_VILLAGES:
                continue
            if classify_slot_is_oasis(s, oasis_meta) or int((s.troops or {}).get("t10", 0) or 0) > 0:
                continue
            m = latest.get(s.xy) or {}
            tgt = self._target_record(s.xy, m or None, targets)
            if not is_koala(tgt) or is_asi(tgt):
                continue
            info = known.get(s.xy)
            if info is not None and (info.get("koala") or info.get("bucket") not in (None,)):
                continue
            if s.list_name in (PENDING_LIST,) or is_holding_list_name(s.list_name):
                continue
            if not m.get("village_id"):
                continue
            candidates.append(s)
        if not candidates:
            return
        with closing(_ro(self.db_path)) as conn:
            server = self._server(conn)
            for s in candidates:
                m = latest[s.xy]
                tvid = int(m["village_id"])
                dr = conn.execute(
                    "SELECT * FROM scout_reports WHERE server=? AND village_id=? "
                    "AND scout_type IN ('defense','both') ORDER BY id DESC LIMIT 1",
                    (server, tvid),
                ).fetchone()
                rr = conn.execute(
                    "SELECT * FROM scout_reports WHERE server=? AND village_id=? "
                    "AND scout_type IN ('resources','both') ORDER BY id DESC LIMIT 1",
                    (server, tvid),
                ).fetchone()
                if dr is not None:
                    d = {
                        "wall": int(dr["wall_level"] or 0),
                        "residence": int(dr["residence_level"] or 0),
                        "palace": int(dr["palace_level"] or 0),
                        "command_center": int(dr["command_center_level"] or 0),
                        "has_defenders": bool(dr["has_defenders"]),
                        "defenders": json.loads(dr["defenders_json"] or "{}"),
                    }
                else:
                    tr = conn.execute(
                        "SELECT * FROM dead_farm_targets WHERE server=? AND village_id=?",
                        (server, tvid),
                    ).fetchone()
                    if tr is None:
                        continue
                    d = {
                        "wall": int(tr["wall_level"] or 0),
                        "residence": int(tr["residence_level"] or 0),
                        "palace": int(tr["palace_level"] or 0),
                        "command_center": int(tr["command_center_level"] or 0),
                        "has_defenders": bool(tr["has_defenders"]),
                        "defenders": json.loads(tr["defender_summary_json"] or "{}"),
                    }
                if not any(int(d.get(f) or 0) > 0 for f in ("wall", "residence", "palace", "command_center")):
                    continue
                resources = int(rr["total_resources"] or 0) if rr is not None else None
                if resources is None:
                    tr = conn.execute(
                        "SELECT resources_json FROM dead_farm_targets WHERE server=? AND village_id=?",
                        (server, tvid),
                    ).fetchone()
                    if tr is not None and tr["resources_json"]:
                        rj = json.loads(tr["resources_json"])
                        resources = int(rj.get("total") or sum(int(rj.get(f) or 0) for f in ("wood", "clay", "iron", "crop")))
                info = known.setdefault(s.xy, {})
                info.update({
                    "village_id": int(s.village_id),
                    "target_village_id": tvid,
                    "player_id": int(m.get("player_id") or 0),
                    "bucket": KOALA_HELD,
                    "discovered_at": now,
                })
                self._koala_set_defense(s.xy, info, d, villages[s.village_id], latest, resources=resources)

    def _koala_cycle(self, villages, slots, latest, targets, raids, now, report) -> None:
        self._koala_now = now
        known = self._targets()
        seen = set(self.state.setdefault("seen_koala_raids", []))
        raid_losses: set[str] = set()
        for r in sorted(raids or [], key=lambda x: float(x.get("at") or 0)):
            xy = str(r.get("xy") or "")
            rid = str(r.get("id"))
            if rid in seen:
                continue
            m = latest.get(xy) or {}
            tgt = self._target_record(xy, m or None, targets)
            info = known.get(xy)
            if not (is_koala(tgt) or (info and info.get("koala"))):
                continue
            seen.add(rid)
            raw_losses = r.get("losses") or 0
            if isinstance(raw_losses, dict):
                losses = _clean(raw_losses)
                lost = sum(losses.values())
            else:
                lost = int(raw_losses or 0)
                losses = {"total": lost} if lost else {}
            sword = str(r.get("sword") or "green").lower()
            if lost <= 0 and sword not in ("red", "yellow"):
                continue
            base = info if info is not None else {"village_id": int(r.get("source_vid") or 0)}
            self._record_koala_loss(xy, base, f"raid:{rid}", float(r.get("at") or now), sword, losses)
            if info and info.get("koala"):
                k = info["koala"]
                at = float(r.get("at") or 0)
                # Ignore historical raids that happened before this KOALA target was admitted.
                start = float(k.get("admitted_at") or info.get("discovered_at") or 0)
                if at and at < start:
                    continue
                if k.get("confirmed_at") and at and at <= float(k["confirmed_at"]):
                    continue
                raid_losses.add(xy)

        self.state["seen_koala_raids"] = sorted(seen)[-20000:]

        for xy, info in list(known.items()):
            k = info.get("koala")
            if info.get("bucket") == "removed_conquered":
                self.state.setdefault("koala_held", {}).pop(xy, None)
                continue
            if not k:
                continue
            vid = int(info.get("village_id") or 0)
            village = villages.get(vid)
            if village is None or vid in DISABLED_VILLAGES:
                continue
            row = self._find_row(slots, xy, vid)
            tgt = self._target_record(xy, latest.get(xy), targets)
            if row is None:
                continue

            icon = int(row.icon or 0)
            if icon not in (2, 3):
                k["ack_icon"] = 0
                k.pop("icon_loss_recorded", None)
            new_icon_loss = False
            if icon in (2, 3) and info.get("bucket") == KOALA_ADMITTED:
                if icon != int(k.get("ack_icon") or 0):
                    new_icon_loss = True
                    kind = "yellow" if icon == 2 else "red"
                    self._record_koala_loss(xy, info, f"icon:{xy}:{now}", now, kind, {})

            if xy in raid_losses or new_icon_loss:
                self._koala_start_loss(xy, info, now)

            if k.get("waiting_scout"):
                if info.get("bucket") != KOALA_HELD or row.active or k.get("park_pending"):
                    self._koala_park(xy, info, village, tgt, slots, report, "koala_loss_waiting_for_defense_scout")
                sent = k.get("scout_sent_at")
                if sent is not None and now > float(sent) + 24 * 3600:
                    sent = None
                if sent is None and now >= float(k.get("retry_scout_at") or 0):
                    if self._send_defense_confirmation(xy, village, villages, tgt, now, report):
                        k["scout_sent_at"] = now
                k["dirty"] = False
                continue

            if info.get("bucket") == KOALA_ADMITTED:
                current = _clean(row.troops)
                minimum = dict(k.get("minimum") or {})
                steady = available_troops(village, home_only=False)
                below = any(current.get(u, 0) < int(n) for u, n in minimum.items())
                unavailable = any(int(n) > int(steady.get(u, 0)) for u, n in minimum.items())
                if below or unavailable:
                    k["dirty"] = True
            elif info.get("bucket") == KOALA_HELD:
                if k.get("retry"):
                    k["dirty"] = True
                if k.get("park_pending") or row.active:
                    reason = str(((self.state.get("koala_held") or {}).get(xy) or {}).get("reason") or "koala_held")
                    self._koala_park(xy, info, village, tgt, slots, report, reason)

            if k.get("dirty"):
                self._koala_evaluate(xy, info, villages, slots, latest, targets, now, report)
        self.sync_koala_gateway()
