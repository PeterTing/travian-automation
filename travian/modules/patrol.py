"""One clearing wave for a red-sword farm target. The same square is not sent twice."""

import re

from travian.config import SERVER

# New payloads use a number. The string forms are the older class names.
LOST_ICONS = {"attack_lost", "attack_lost_small"}

TRIBE_NAMES = {
    1: "羅馬",
    2: "條頓",
    3: "高盧",
    6: "埃及",
    7: "匈奴",
    8: "斯巴達",
}

# Troop field on the rally-point form, and the name shown in Telegram.
# The same t4 is a different unit in each tribe. A Hun village has no 雷法.
UNITS = {
    1: {"t5": "禁衛騎", "t6": "將軍騎"},
    2: {"t5": "聖騎士", "t6": "條頓騎"},
    3: {"t4": "雷法", "t5": "德魯伊", "t6": "海頓"},
    6: {"t5": "安胡爾", "t6": "雷謝夫"},
    7: {"t4": "草原騎士", "t5": "馬弓手", "t6": "掠奪者"},
    8: {"t5": "艾爾皮達", "t6": "科林斯"},
}

# Clearing cavalry: Roman Equites Imperatoris, Teutonic Knight, Theutates Thunder, Steppe Rider.
DEFAULT_UNIT = {1: "t5", 2: "t6", 3: "t4", 6: "t6", 7: "t4", 8: "t6"}
# These tribes always clear with this cavalry. Egyptians and Spartans do not clear.
FORCED_UNIT = {1: "t5", 2: "t6", 3: "t4", 7: "t4"}
NO_CLEAR_TRIBES = {6, 8}
DEFAULT_COUNT = 200
TROOP_CHECK_SECONDS = 3600
# Fields per hour on a 1x world. The slowest troop in a wave sets its arrival.
UNIT_FIELDS_PER_HOUR = {
    # t1-t6 match support.travian.com article 187 (Infantry and Cavalry Units comparison table).
    # t7-t10 (siege, chief, settler) are not in that table and are kept as before.
    1: {"t1": 6, "t2": 5, "t3": 7, "t4": 16, "t5": 14, "t6": 10, "t7": 4, "t8": 3, "t9": 4, "t10": 5},
    2: {"t1": 7, "t2": 7, "t3": 6, "t4": 9, "t5": 10, "t6": 9, "t7": 4, "t8": 3, "t9": 4, "t10": 5},
    3: {"t1": 7, "t2": 6, "t3": 17, "t4": 19, "t5": 16, "t6": 13, "t7": 4, "t8": 3, "t9": 5, "t10": 5},
    6: {"t1": 7, "t2": 6, "t3": 7, "t4": 16, "t5": 15, "t6": 10, "t7": 4, "t8": 3, "t9": 5, "t10": 5},
    7: {"t1": 6, "t2": 6, "t3": 19, "t4": 16, "t5": 15, "t6": 14, "t7": 4, "t8": 3, "t9": 5, "t10": 5},
    8: {"t1": 6, "t2": 9, "t3": 8, "t4": 6, "t5": 16, "t6": 9, "t7": 4, "t8": 3, "t9": 5, "t10": 5},
}

# First troop icon on the send form. u1 Roman, u21 Gaul, u51 Egyptian, u61 Hun, u71 Spartan.
SPRITE_TRIBE = (
    (1, 10, 1),
    (11, 20, 2),
    (21, 30, 3),
    (51, 60, 6),
    (61, 70, 7),
    (71, 80, 8),
)


def target_key(list_id, x, y) -> str:
    return f"{list_id}:{int(x)}:{int(y)}"


def sword_color(icon) -> str | None:
    """Last-raid icon as a sword colour.

    Page data uses numbers: 1 won without losses (green), 2 won with losses (yellow),
    3 lost (red). The drawn row uses class names such as attack_won_withoutLosses_small,
    attack_won_withLosses_small and attack_lost_small.
    """
    text = str(icon or "").strip().lower()
    if not text or text == "-":
        return None
    if text == "3" or "attack_lost" in text:
        return "red"
    if text == "2" or ("withlosses" in text and "withoutlosses" not in text):
        return "yellow"
    if text == "1" or "withoutlosses" in text:
        return "green"
    return None


def tribe_from_sprite(unit_class: int | None) -> int | None:
    """Map the send-form troop icon to a tribe. This is the village on screen, not the account."""
    try:
        number = int(unit_class)
    except (TypeError, ValueError):
        return None
    for low, high, tribe in SPRITE_TRIBE:
        if low <= number <= high:
            return tribe
    return None


def units_for(tribe: int | None) -> dict:
    return UNITS.get(tribe) or {}


def _as_int(value):
    try:
        return int(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def normalize_patrol(raw: dict | None) -> dict:
    patrol = raw or {}
    count = patrol.get("count")
    try:
        count = int(count)
    except (TypeError, ValueError):
        count = DEFAULT_COUNT
    if count < 1:
        count = DEFAULT_COUNT
    account = _as_int(patrol.get("account_tribe"))
    if account is None:
        account = _as_int(patrol.get("tribe"))
    units = {}
    for key, value in (patrol.get("units") or {}).items():
        tribe_id = _as_int(key)
        if tribe_id in UNITS and value in UNITS[tribe_id]:
            units[str(tribe_id)] = value
    legacy_unit = patrol.get("unit") or None
    if legacy_unit and account in UNITS and legacy_unit in UNITS[account] and str(account) not in units:
        units[str(account)] = legacy_unit
    villages = {}
    for key, value in (patrol.get("villages") or {}).items():
        if isinstance(value, dict):
            tribe_id = _as_int(value.get("tribe"))
            name = str(value.get("name") or "")
        else:
            tribe_id = _as_int(value)
            name = ""
        if tribe_id not in UNITS:
            tribe_id = None
        villages[str(key)] = {"name": name, "tribe": tribe_id}
    clear_cap = _as_int(patrol.get("clear_cap"))
    if clear_cap is not None and clear_cap < 1:
        clear_cap = None
    return {
        "enabled": bool(patrol.get("enabled", True)),
        "count": count,
        # Optional hard cap on one clearing wave. Unset/0 = no cap (Peter 2026-12-19).
        "clear_cap": clear_cap,
        "unit": None,
        "tribe": account,
        "account_tribe": account,
        "units": units,
        "villages": villages,
        "sent": dict(patrol.get("sent") or {}),
        "failed": dict(patrol.get("failed") or {}),
        "checked_at": _as_float(patrol.get("checked_at")),
        "allowance": _allowance(patrol.get("allowance")),
        "paused": dict(patrol.get("paused") or {}),
    }


def _allowance(raw) -> dict:
    out = {}
    for key, value in (raw or {}).items():
        if not isinstance(value, dict):
            continue
        try:
            waves = int(value.get("waves") or 0)
        except (TypeError, ValueError):
            waves = 0
        out[str(key)] = {"waves": max(0, waves)}
    return out


def _as_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def clear_choice(patrol: dict, tribe: int | None = None) -> tuple[str, int, str, str]:
    """Unit for one village's tribe. Gaul is always Thunder, Hun is always Steppe Rider."""
    tribe = _as_int(tribe)
    options = units_for(tribe)
    if not options:
        options = {"t4": "騎兵"}
    forced = FORCED_UNIT.get(tribe)
    field = forced if forced in options else None
    if field is None:
        field = (patrol.get("units") or {}).get(str(tribe)) if tribe is not None else None
    default = DEFAULT_UNIT.get(tribe, "t4")
    if field not in options:
        field = default if default in options else next(iter(options))
    tribe_name = TRIBE_NAMES.get(tribe, "這個村莊")
    return field, int(patrol.get("count") or DEFAULT_COUNT), tribe_name, options[field]


def troop_check_due(patrol: dict, now: float) -> bool:
    """Home troops are counted once an hour, then the spare cavalry can clear."""
    return now - _as_float(patrol.get("checked_at")) >= TROOP_CHECK_SECONDS


def clearing_budget(home: dict, farm_need: dict, unit: str, count: int = DEFAULT_COUNT) -> dict:
    """A clear leaves every active farm row's troops at home.

    The clear unit itself must be more than one wave. After that wave leaves,
    what remains still covers one farm send of every switched-on row.
    """
    have = int((home or {}).get(unit) or 0)
    keep = int((farm_need or {}).get(unit) or 0)
    spare = have - keep
    waves = 0
    left = have
    # Only this cavalry is spent. A shortage of another farm unit must not block the clear.
    if count > 0:
        while left > count and (left - count) >= keep:
            waves += 1
            left -= count
    return {"home": have, "farm": keep, "spare": spare, "waves": waves, "count": count}


def can_resume_row(home: dict, active_need: dict, row_troops: dict, unit: str, count: int) -> bool:
    """After one clear, home still covers the open rows plus this paused row."""
    if not home or not row_troops or count <= 0:
        return False
    have = int(home.get(unit) or 0)
    if have <= count:
        return False
    need: dict[str, int] = {}
    for source in (active_need or {}, row_troops or {}):
        for key, required in source.items():
            try:
                required = int(required)
            except (TypeError, ValueError):
                continue
            if required > 0:
                need[str(key)] = need.get(str(key), 0) + required
    left = {str(key): int(value) for key, value in home.items()}
    left[unit] = left.get(unit, 0) - count
    return all(left.get(key, 0) >= required for key, required in need.items())


def next_unit(patrol: dict, tribe: int) -> str | None:
    """Cycle the saved unit for one tribe. Other tribes stay on their own default."""
    options = list(units_for(tribe))
    if not options:
        return None
    current = clear_choice(patrol, tribe)[0]
    return options[(options.index(current) + 1) % len(options)] if current in options else options[0]


def _unix_time(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 1_000_000_000:
        return None
    return number


def travel_seconds(distance, fields_per_hour) -> int | None:
    """One-way travel. A later departure arrives later by exactly that gap, at any speed."""
    try:
        fields = float(distance)
        speed = float(fields_per_hour)
    except (TypeError, ValueError):
        return None
    if fields <= 0 or speed <= 0:
        return None
    return int(fields / speed * 3600)


def slowest_fields_per_hour(tribe: int | None, troops: dict) -> float | None:
    table = UNIT_FIELDS_PER_HOUR.get(tribe) or {}
    speeds = [table[unit] for unit, count in (troops or {}).items() if count and unit in table]
    return min(speeds) if speeds else None


def stamp_clear_arrival(record: dict, depart: float, distance, tribe: int | None, unit: str | None) -> None:
    record["clear_at"] = depart
    speed = (UNIT_FIELDS_PER_HOUR.get(tribe) or {}).get(unit or "")
    seconds = travel_seconds(distance, speed)
    if seconds:
        record["clear_arrive"] = depart + seconds


def stamp_farm_arrival(record: dict, depart: float, distance, tribe: int | None, troops: dict, exact: float | None = None) -> None:
    record["farm_at"] = depart
    if exact:
        record["farm_arrive"] = exact
    else:
        seconds = travel_seconds(distance, slowest_fields_per_hour(tribe, troops))
        if seconds:
            record["farm_arrive"] = depart + seconds
    if record.get("clear_arrive") or not record.get("clear_at") or not record.get("farm_at") or not record.get("farm_arrive"):
        return
    farm_speed = slowest_fields_per_hour(tribe, troops)
    clear_speed = (UNIT_FIELDS_PER_HOUR.get(tribe) or {}).get(record.get("unit") or "")
    if not farm_speed or not clear_speed:
        return
    farm_travel = float(record["farm_arrive"]) - float(record["farm_at"])
    if farm_travel <= 0:
        return
    record["clear_arrive"] = float(record["clear_at"]) + farm_travel * (farm_speed / clear_speed)


def target_kind(slot: dict) -> str:
    """Oasis gets a clear. A named player or Natars is turned off.

    A blank name is not proof of a player. Oasis lists and unnamed targets stay
    on the clear path. The game often omits the oasis name while the report
    still says Unoccupied oasis.
    """
    name = str(slot.get("target_name") or "").lower()
    list_name = str(slot.get("list_name") or "").lower()
    if any(word in name for word in ("natar", "納塔", "纳塔")):
        return "other"
    if any(word in name for word in ("oasis", "綠洲", "绿洲")):
        return "oasis"
    if any(word in list_name for word in ("oasis", "綠洲", "绿洲", "wood", "crop", "iron", "brick")):
        return "oasis"
    if name.strip():
        return "other"
    return "unknown"


def patrol_action(slot: dict, patrol: dict, tribe: int | None = None, now: float | None = None) -> str:
    """What to do with one red-sword target.

    A red sword that returns before the farm wave sent after this clear could arrive
    belongs to an older raid that was already on the road. Only the arrival of that
    followed wave decides whether to clear again. Natars are turned off: one cavalry
    wave does not leave them empty, so the 11-minute farm cycle keeps losing.
    """
    icon = str(slot.get("icon") or "")
    if icon not in {"3", *LOST_ICONS} and "attack_lost" not in icon:
        return "none"
    if target_kind(slot) == "other":
        return "stop"
    key = target_key(slot["list_id"], slot["x"], slot["y"])
    record = (patrol.get("sent") or {}).get(key)
    if not record:
        return "send"
    slot_village = str(slot.get("village_id") or "")
    record_village = str(record.get("village_id") or "")
    if record_village and slot_village and record_village != slot_village:
        return "send"
    if slot_village and not record_village:
        record["village_id"] = slot_village
    arrive = _unix_time(record.get("farm_arrive"))
    battle = _unix_time(slot.get("raid_at"))
    if arrive is not None and now is not None and float(now) > arrive + 120 and (battle is None or battle + 120 >= arrive):
        return "send"
    if arrive is None or battle is None:
        return "wait"
    if battle + 120 < arrive:
        return "wait"
    return "send"


def read_player(page) -> dict:
    """Account tribe, plus each village.

    On Rise of Governors the account tribe is only the hero. Conquered villages keep
    their own tribe, and the first three settled villages are chosen one by one.
    """
    raw = page.evaluate(
        """() => {
            const script = [...document.scripts].map((node) => node.textContent || "")
                .find((text) => text.includes("viewData: "));
            if (!script) return null;
            const marker = "viewData: ";
            const start = script.indexOf(marker);
            if (start < 0) return null;
            let depth = 0;
            let end = start + marker.length;
            for (let index = end; index < script.length; index += 1) {
                const char = script[index];
                if (char === "{") depth += 1;
                else if (char === "}") {
                    depth -= 1;
                    if (depth === 0) {
                        end = index + 1;
                        break;
                    }
                }
            }
            let data;
            try {
                data = JSON.parse(script.slice(start + marker.length, end));
            } catch (error) {
                return null;
            }
            const own = data.ownPlayer || (data.bootstrapData && data.bootstrapData.ownPlayer) || {};
            const villages = [];
            const push = (village, active) => {
                if (!village || village.id == null) return;
                villages.push({
                    id: village.id,
                    name: village.name || "",
                    tribe: village.tribeId == null ? null : village.tribeId,
                    active: Boolean(active),
                });
            };
            for (const village of own.villages || []) push(village, false);
            push(own.village, true);
            for (const farmList of own.farmLists || []) push(farmList.ownerVillage, false);
            const img = document.querySelector("img.unit");
            let sprite = null;
            if (img) {
                const match = String(img.className || "").match(/\\bu(\\d+)\\b/);
                if (match) sprite = Number(match[1]);
            }
            const sample = (own.villages || [])[0] || own.village || {};
            return {
                account: own.tribeId == null ? null : own.tribeId,
                villages,
                sprite,
                sample_keys: Object.keys(sample).slice(0, 12),
            };
        }"""
    ) or {}
    account = _as_int(raw.get("account"))
    sprite = tribe_from_sprite(raw.get("sprite"))
    by_id = {}
    active_id = None
    for village in raw.get("villages") or []:
        key = str(village.get("id"))
        current = by_id.get(key) or {"name": "", "tribe": None}
        if village.get("name"):
            current["name"] = str(village["name"])
        tribe = _as_int(village.get("tribe"))
        if tribe in UNITS:
            current["tribe"] = tribe
        if village.get("active"):
            active_id = key
        by_id[key] = current
    if active_id and sprite in UNITS:
        by_id[active_id]["tribe"] = sprite
    return {
        "account": account,
        "active_id": active_id,
        "sprite": sprite,
        "villages": by_id,
        "sample_keys": list(raw.get("sample_keys") or []),
    }


def remember_villages(patrol: dict, player: dict) -> dict:
    """Keep the last tribe read for each village. A later read replaces an older one."""
    villages = dict(patrol.get("villages") or {})
    for key, info in (player.get("villages") or {}).items():
        previous = dict(villages.get(key) or {"name": "", "tribe": None})
        if info.get("name"):
            previous["name"] = info["name"]
        if info.get("tribe") in UNITS:
            previous["tribe"] = info["tribe"]
        villages[key] = previous
    patrol["villages"] = villages
    if player.get("account") in UNITS:
        patrol["account_tribe"] = player["account"]
        patrol["tribe"] = player["account"]
    return villages


def list_is_off(slots: list) -> bool:
    """Every target on the list is switched off. Missing data does not count as off."""
    return bool(slots) and all(slot.get("active_state") == "off" for slot in slots)


def list_has_active(slots: list) -> bool:
    """A farm list is in use only when at least one target is switched on."""
    return any(slot.get("active") for slot in slots)


def wave_need(slots: list) -> dict:
    """Troops one send of these active targets will take from home."""
    need: dict[str, int] = {}
    for slot in slots:
        if not slot.get("active"):
            continue
        for unit, count in (slot.get("troops") or {}).items():
            try:
                count = int(count)
            except (TypeError, ValueError):
                continue
            if count > 0:
                need[str(unit)] = need.get(str(unit), 0) + count
    return need


def enough_for_farm(home: dict, need: dict, committed: dict, unit: str, count: int) -> str:
    """Empty when this clear still leaves a full farm-list wave at home."""
    if not home:
        return "home troops unread"
    left = {key: int(value) for key, value in home.items()}
    for key, used in (committed or {}).items():
        left[key] = left.get(key, 0) - int(used)
    available = left.get(unit, 0)
    if available <= int(count):
        return f"{unit} home {available} needs more than {count} before a clear"
    left[unit] = available - int(count)
    if left.get(unit, 0) < 0:
        have = int((home or {}).get(unit) or 0)
        used = int((committed or {}).get(unit) or 0)
        return f"{unit} home {have} already out {used} clear {count}"
    short = []
    for key, required in (need or {}).items():
        try:
            required = int(required)
        except (TypeError, ValueError):
            continue
        if required > 0 and left.get(key, 0) < required:
            short.append(f"{key} left {left.get(key, 0)} farm {required}")
    return ", ".join(short)


def red_sword_slots(page) -> list[dict]:
    """Active farm-list rows whose latest raid icon is a loss."""
    raw = page.evaluate(
        """() => {
            const script = [...document.scripts].map((node) => node.textContent || "")
                .find((text) => text.includes('"farmLists"'));
            if (!script) return [];
            const marker = "viewData: ";
            const start = script.indexOf(marker);
            if (start < 0) return [];
            let depth = 0;
            let end = start + marker.length;
            for (let index = end; index < script.length; index += 1) {
                const char = script[index];
                if (char === "{") depth += 1;
                else if (char === "}") {
                    depth -= 1;
                    if (depth === 0) {
                        end = index + 1;
                        break;
                    }
                }
            }
            let data;
            try {
                data = JSON.parse(script.slice(start + marker.length, end));
            } catch (error) {
                return [];
            }
            const troopMap = (slot) => {
                const raw = slot.troops || slot.units || slot.troopCounts || slot.unitCounts || slot.troop || {};
                const out = {};
                const put = (key, value) => {
                    const match = String(key).match(/(\\d+)/);
                    const count = Number(value && value.count != null ? value.count : value);
                    if (!match || !Number.isFinite(count) || count <= 0) return;
                    out["t" + match[1]] = (out["t" + match[1]] || 0) + count;
                };
                if (Array.isArray(raw)) {
                    raw.forEach((item, index) => {
                        if (item && typeof item === "object") put(item.id || item.unit || item.nr || index + 1, item.count ?? item.amount ?? item.number);
                        else put(index + 1, item);
                    });
                } else if (raw && typeof raw === "object") {
                    for (const [key, value] of Object.entries(raw)) put(key, value);
                }
                return out;
            };
            const drawnClass = (id) => {
                const box = document.querySelector('input[name="selectOne"][data-slot-id="' + id + '"]');
                const row = box && box.closest("tr");
                const mark = row && row.querySelector("i.lastRaidState");
                return mark ? String(mark.className) : "";
            };
            const found = [];
            for (const farmList of (data.ownPlayer && data.ownPlayer.farmLists) || []) {
                const slots = farmList.slots || farmList.targets || [];
                let order = 0;
                for (const slot of slots) {
                    const raid = slot.lastRaid || {};
                    const target = slot.target || slot.coordinates || {};
                    const icon = raid.icon || raid.state || raid.type || "";
                    if (target.x === undefined || target.y === undefined) continue;
                    const targetType = String(
                        target.type ?? target.targetType ?? target.kind ?? slot.targetType ?? slot.type ?? ""
                    );
                    found.push({
                        order: order++,
                        list_id: farmList.id,
                        village_id: farmList.ownerVillage ? farmList.ownerVillage.id : null,
                        slot_id: slot.id,
                        target_id: target.id != null ? Number(target.id) : null,
                        x: target.x,
                        y: target.y,
                        distance: Number(slot.distance || target.distance || 0) || null,
                        icon: String(icon),
                        raid_class: drawnClass(slot.id),
                        raid_at: String(raid.time || raid.date || raid.id || ""),
                        last_raid_haul: (() => {
                            const rr = raid.raidedResources;
                            if (rr == null) return null;
                            if (typeof rr === "number" && Number.isFinite(rr)) return rr;
                            if (typeof rr === "object") {
                                return Number(rr.lumber || rr.wood || 0) + Number(rr.clay || 0) + Number(rr.iron || 0) + Number(rr.crop || 0);
                            }
                            return null;
                        })(),
                        last_raid_booty_max: raid.bootyMax != null ? Number(raid.bootyMax) || 0 : 0,
                        total_booty: slot.totalBooty != null ? slot.totalBooty : null,
                        raid_fields: Object.fromEntries(
                            Object.entries(raid).filter(([, value]) => (
                                value == null || ["string", "number", "boolean"].includes(typeof value)
                            ))
                        ),
                        target_name: [
                            target.name, target.villageName, target.playerName,
                            slot.name, slot.villageName, slot.playerName,
                        ].filter(Boolean).join(" "),
                        target_type: targetType,
                        village_name: String(target.villageName || slot.villageName || ""),
                        player_name: String(target.playerName || slot.playerName || ""),
                        disabled_note: String(
                            slot.deactivationReason ?? slot.disabledReason ?? slot.inactiveReason ?? slot.deactivatedBy ?? ""
                        ),
                        is_oasis: (target.isOasis === true || slot.isOasis === true || /oasis/i.test(targetType)) ? true
                            : /oasis|綠洲|绿洲/i.test([
                            target.name, target.villageName, target.playerName,
                            slot.name, slot.villageName,
                        ].filter(Boolean).join(" ")) ? true : (
                            [target.name, target.villageName, slot.name, slot.villageName].filter(Boolean).length
                                ? false : null
                        ),
                        active: slot.isActive === true,
                        active_state: slot.isActive === true ? "on" : (slot.isActive === false ? "off" : "missing"),
                        troops: troopMap(slot),
                        running: Array.isArray(slot.runningAttacks) ? slot.runningAttacks.length : Number(slot.runningAttacks || 0),
                        is_running: slot.isRunning === true,
                        keys: found.length === 0 ? Object.keys(slot).slice(0, 24) : undefined,
                        target_keys: found.length === 0 ? Object.keys(target).slice(0, 24) : undefined,
                    });
                }
            }
            return found;
        }"""
    )
    slots = list(raw or [])
    from travian.modules import target_admission
    target_admission.remember([], [s for s in slots if isinstance(s, dict)])
    return slots


def _set_input(box, value) -> None:
    text = str(value)
    box.fill(text)
    box.evaluate(
        """(el, next) => {
            el.value = next;
            el.dispatchEvent(new Event("input", {bubbles: true}));
            el.dispatchEvent(new Event("change", {bubbles: true}));
        }""",
        text,
    )


def _click_locator(box) -> bool:
    try:
        box.click(timeout=4_000)
        return True
    except Exception:
        try:
            box.evaluate("el => el.click()")
            return True
        except Exception:
            return False


def _goto(page, url: str) -> None:
    """One navigation. If the previous confirm is still loading, wait and try once more."""
    last_error = None
    for _ in range(2):
        try:
            page.goto(url, wait_until="domcontentloaded")
            return
        except Exception as error:
            last_error = error
            message = str(error)
            if "NS_BINDING_ABORTED" not in message and "detached" not in message:
                raise
            page.wait_for_timeout(800)
    raise last_error


def _send_url(village_id) -> str:
    url = f"{SERVER}/building?id=16&tt=2"
    if village_id:
        url += f"&newdid={int(village_id)}"
    return url


def village_on_form(page, village_id) -> dict:
    """Tribe of the village whose send form is open. The troop icon wins over the account tribe."""
    player = read_player(page)
    key = str(int(village_id)) if village_id else ""
    active_id = player.get("active_id")
    if not active_id and player.get("sprite") in UNITS and key:
        player["villages"].setdefault(key, {"name": "", "tribe": None})
        player["villages"][key]["tribe"] = player["sprite"]
        active_id = key
    info = dict((player.get("villages") or {}).get(key) or {"name": "", "tribe": None})
    mismatch = bool(active_id and key and active_id != key)
    # newdid can leave the troop icon on the requested village while the JSON id lags.
    if mismatch and key and f"newdid={int(key)}" in page.url and player.get("sprite") in UNITS:
        mismatch = False
        info["tribe"] = player["sprite"]
    return {
        "player": player,
        "id": key,
        "name": info.get("name") or "",
        "tribe": None if mismatch else info.get("tribe"),
        "mismatch": mismatch,
        "active_id": active_id,
    }


def learn_village(page, village_id) -> dict:
    """Open that village's send form and read its tribe. Does not fill or submit."""
    if not village_id:
        return {"tribe": None, "player": {}}
    _goto(page, _send_url(village_id))
    try:
        page.locator('input[name="t1"], input[name$="[t1]"]').first.wait_for(timeout=8_000)
    except Exception:
        return {"tribe": None, "player": {}, "reason": "send form missing"}
    village = village_on_form(page, village_id)
    return {
        "tribe": village["tribe"],
        "name": village["name"],
        "mismatch": village["mismatch"],
        "player": village["player"],
        "reason": "wrong village" if village["mismatch"] else "",
    }


def _home_troops(page) -> dict:
    """Troops still in the village. The form shows them as the number after the slash."""
    raw = page.evaluate(
        r"""() => {
            const inputs = [...document.querySelectorAll("input")].filter((el) => (
                /t\d+/.test(el.name) && el.type !== "hidden"
            ));
            return inputs.map((el) => {
                const unit = (el.name.match(/t\d+/) || [""])[0];
                const cell = el.closest("td");
                const link = cell && cell.querySelector("a");
                let available = null;
                if (link) {
                    const click = link.getAttribute("onclick") || "";
                    const fromClick = click.match(/\.val\((\d+)\)/);
                    if (fromClick) available = Number(fromClick[1]);
                    else {
                        const digits = (link.textContent || "").replace(/\D/g, "");
                        if (digits) available = Number(digits);
                    }
                }
                return {unit, available};
            }).filter((row) => row.unit);
        }"""
    )
    home: dict[str, int] = {}
    notes = []
    for row in raw or []:
        unit = str(row.get("unit") or "")
        available = row.get("available")
        if available is None:
            notes.append(f"{unit}:{row.get('text')}")
            continue
        try:
            home[unit] = max(home.get(unit, 0), int(available))
        except (TypeError, ValueError):
            notes.append(f"{unit}:{row.get('text')}")
    if not home and raw:
        # Form loaded with unit inputs, but no unit has an available-count link: 0 troops at home.
        return {str(row["unit"]): 0 for row in raw if row.get("unit")}
    if not home:
        print(f"patrol home unread {' | '.join(notes[:4])}", flush=True)
        try:
            with open("/tmp/send-home.html", "w", encoding="utf-8") as handle:
                handle.write(page.content())
        except Exception:
            pass
    return home


def outgoing_marks(page, village_id, wanted: list[tuple[int, int]] | None = None) -> set[tuple[int, int]]:
    """Coordinates with an attack that is still going out, not one that is coming home."""
    labels = [f"({x}|{y})" for x, y in (wanted or [])]
    _goto(page, f"{SERVER}/building?id=16&tt=1&newdid={int(village_id)}")
    try:
        page.locator("#movements, table.movements, .troopMovements").first.wait_for(timeout=8_000)
    except Exception:
        page.wait_for_timeout(1_000)
    raw = page.evaluate(
        """(labels) => {
            const root = document.querySelector("#movements")
                || document.querySelector("table.movements")
                || document.querySelector(".troopMovements");
            const scope = root || document.body;
            const blocks = [...scope.querySelectorAll("tbody")]
                .map((el) => el.innerText.replace(/\\s+/g, " ").trim())
                .filter((text) => labels.some((label) => text.includes(label)));
            const left = [];
            for (const row of blocks) {
                if (row.includes("歸來") || row.includes("掠奪") || !row.includes("攻擊")) continue;
                for (const label of labels) {
                    if (row.includes(label)) left.push(label);
                }
            }
            return {hits: blocks.slice(0, 24), left};
        }""",
        labels,
    ) or {}
    for row in raw.get("hits") or []:
        print(f"patrol move {row[:220]}", flush=True)
    found = set()
    for label in raw.get("left") or []:
        try:
            x_text, y_text = str(label).strip("()").split("|", 1)
            found.add((int(x_text), int(y_text)))
        except ValueError:
            continue
    return found


def outgoing_raid_to(page, village_id, x: int, y: int) -> bool | None:
    """True when this village has a raid still going out to (x|y).

    A clearing wave is a rally-point raid, shown as "<village> 掠奪未被佔領的綠洲 (x|y)".
    Returning waves ("由 ... 歸來") do not count. None means the movements could not be read.
    """
    label = f"({int(x)}|{int(y)})"
    try:
        _goto(page, f"{SERVER}/building?id=16&tt=1&newdid={int(village_id)}")
        try:
            page.locator("table.troop_details, #movements, table.movements, .troopMovements, #build").first.wait_for(timeout=8_000)
        except Exception:
            page.wait_for_timeout(1_000)
        raw = page.evaluate(
            r"""() => {
                const details = [...document.querySelectorAll("table.troop_details")];
                if (details.length) {
                    return details.map((el) => el.innerText.replace(/\s+/g, " ").trim());
                }
                const root = document.querySelector("#movements")
                    || document.querySelector("table.movements")
                    || document.querySelector(".troopMovements");
                if (root) {
                    return [...root.querySelectorAll("tbody")].map((el) => el.innerText.replace(/\s+/g, " ").trim());
                }
                if (document.querySelector("#build, .rallyPoint")) {
                    return [];
                }
                return null;
            }"""
        )
    except Exception:
        return None
    if raw is None:
        return None
    for row in raw:
        text = str(row)
        for mark in ("‎", "‏", "‪", "‫", "‬", "‭", "‮", " "):
            text = text.replace(mark, "")
        text = text.replace("−", "-").replace("–", "-")
        if label not in text:
            continue
        if "歸來" in text or "归来" in text:
            continue
        if any(word in text for word in ("掠奪", "掠夺", "搶奪", "抢夺", "攻擊", "攻击")):
            return True
    return False


def send_clear(page, *, village_id, x: int, y: int, patrol: dict, need: dict | None = None, committed: dict | None = None) -> dict:
    """Send one attack from this village. The unit is chosen after the form shows that village's troops."""
    if not village_id:
        return {"ok": False, "reason": "village missing"}
    _goto(page, _send_url(village_id))
    try:
        page.locator('input[name="t1"], input[name$="[t1]"]').first.wait_for(timeout=8_000)
    except Exception:
        return {"ok": False, "reason": "send form missing"}
    village = village_on_form(page, village_id)
    if village["mismatch"]:
        return {"ok": False, "reason": f"wrong village {village['active_id']}", "player": village["player"]}
    tribe = village["tribe"]
    if tribe not in UNITS:
        return {"ok": False, "reason": "village tribe unknown", "player": village["player"]}
    unit, count, tribe_name, unit_name = clear_choice(patrol, tribe)
    home = _home_troops(page)
    short = enough_for_farm(home, need or {}, committed or {}, unit, count)
    if short:
        return {
            "ok": False,
            "reason": short,
            "held": True,
            "home": home,
            "tribe": tribe,
            "unit": unit,
            "unit_name": unit_name,
            "player": village["player"],
        }
    field = page.locator(f'input[name="{unit}"], input[name$="[{unit}]"]')
    if field.count() == 0:
        return {
            "ok": False,
            "reason": "unit missing",
            "tribe": tribe,
            "unit": unit,
            "player": village["player"],
        }
    _set_input(field.first, count)
    form = field.first.locator("xpath=ancestor::form[1]")
    x_box = form.locator('input[name="x"], input[name="xCoord"]')
    y_box = form.locator('input[name="y"], input[name="yCoord"]')
    if x_box.count() == 0 or y_box.count() == 0:
        return {"ok": False, "reason": "coordinates missing", "tribe": tribe, "unit": unit}
    _set_input(x_box.first, int(x))
    _set_input(y_box.first, int(y))
    attack = form.locator('input[name="eventType"][value="3"]')
    if attack.count():
        attack.first.check()
    submit = form.locator("button#btn_ok, button.green, button[type=submit]")
    if submit.count() == 0:
        return {"ok": False, "reason": "send button missing", "tribe": tribe, "unit": unit}
    if not _click_locator(submit.first):
        return {"ok": False, "reason": "send click missed", "tribe": tribe, "unit": unit}
    page.wait_for_timeout(800)
    clear_arrive = page.evaluate(
        """() => {
            const now = Date.now() / 1000;
            let best = null;
            for (const node of document.querySelectorAll(".timer")) {
                const raw = node.getAttribute("value") || node.getAttribute("data-end") || "";
                const number = Number(raw);
                if (!Number.isFinite(number) || number <= 30) continue;
                const at = number > 1000000000 ? number : now + number;
                if (best === null || at > best) best = at;
            }
            return best;
        }"""
    )
    confirm = page.locator("button#confirmSendTroops")
    if confirm.count() == 0:
        confirm = page.locator("button.rallyPointConfirm")
    if confirm.count():
        shown = page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
        compact = (
            str(shown)
            .replace(" ", "")
            .replace("−", "-")
            .replace("–", "-")
            .replace("—", "-")
        )
        wanted = f"{int(x)}|{int(y)}"
        if wanted not in compact:
            return {
                "ok": False,
                "reason": f"confirm target is not {wanted}",
                "tribe": tribe,
                "unit": unit,
                "player": village["player"],
            }
        if not _click_locator(confirm.first):
            return {"ok": False, "reason": "confirm missing", "tribe": tribe, "unit": unit}
        for _ in range(8):
            page.wait_for_timeout(500)
            try:
                if confirm.count() == 0 or not confirm.first.is_visible():
                    break
            except Exception:
                break
        else:
            pass
        try:
            if confirm.count() and confirm.first.is_visible():
                return {"ok": False, "reason": "still on confirm", "tribe": tribe, "unit": unit}
        except Exception:
            pass
    elif page.locator('input[type="text"][name="t1"], input[type="text"][name$="[t1]"]').count():
        return {"ok": False, "reason": "still on send form", "tribe": tribe, "unit": unit}
    error = page.locator(".error, .errorMessage")
    if error.count():
        try:
            visible = error.first.is_visible()
        except Exception:
            visible = False
        if visible:
            text = (error.first.inner_text() or "").strip()
            if text:
                return {"ok": False, "reason": text[:120], "tribe": tribe, "unit": unit}
    return {
        "ok": True,
        "tribe": tribe,
        "tribe_name": tribe_name,
        "unit": unit,
        "unit_name": unit_name,
        "count": count,
        "clear_arrive": clear_arrive,
        "village_name": village["name"],
        "player": village["player"],
    }


def confirm_duration(page) -> float | None:
    """One-way travel time shown on the send-confirm page, in seconds."""
    try:
        text = page.evaluate(
            r"""() => {
                for (const el of document.querySelectorAll(".in, .duration")) {
                    const match = (el.innerText || "").match(/(\d+):(\d{2}):(\d{2})/);
                    if (match) return match[0];
                }
                return "";
            }"""
        ) or ""
    except Exception:
        return None
    return parse_duration(text)


def parse_duration(text: str) -> float | None:
    match = re.search(r"(\d+):(\d{2}):(\d{2})", str(text or ""))
    if not match:
        return None
    hours, minutes, seconds = (int(part) for part in match.groups())
    return float(hours * 3600 + minutes * 60 + seconds)


def send_clear_wave(page, *, village_id, x: int, y: int, decide, dry_run: bool = False) -> dict:
    """Send one clearing attack from this village to one row's target.

    decide(tribe, home) reads the open form's tribe and home troops and returns
    {"units": {field: count}} to send, or {"skip": reason}. Nothing is filled when
    it skips. The confirm page must show the target before the final click.
    The travel time on the confirm page comes back as "duration". With dry_run the
    form stops at the confirm page and nothing is sent (a travel-time probe).
    """
    if not village_id:
        return {"ok": False, "reason": "village missing"}
    _goto(page, _send_url(village_id))
    try:
        page.locator('input[name="t1"], input[name$="[t1]"]').first.wait_for(timeout=8_000)
    except Exception:
        return {"ok": False, "reason": "send form missing"}
    village = village_on_form(page, village_id)
    if village["mismatch"]:
        return {"ok": False, "reason": f"wrong village {village['active_id']}", "player": village["player"]}
    tribe = village["tribe"]
    if tribe not in UNITS:
        return {"ok": False, "reason": "village tribe unknown", "player": village["player"]}
    home = _home_troops(page)
    if not home:
        return {"ok": False, "reason": "home troops unread", "tribe": tribe, "player": village["player"]}
    decision = decide(tribe, home) or {}
    if decision.get("skip"):
        return {
            "ok": False,
            "held": True,
            "reason": decision["skip"],
            "decision": decision,
            "tribe": tribe,
            "home": home,
            "player": village["player"],
        }
    units = {str(key): int(value) for key, value in (decision.get("units") or {}).items() if int(value) > 0}
    if not units:
        return {"ok": False, "reason": "nothing to send", "tribe": tribe, "player": village["player"]}
    form = None
    for unit, count in units.items():
        field = page.locator(f'input[name="{unit}"], input[name$="[{unit}]"]')
        if field.count() == 0:
            return {"ok": False, "reason": f"unit missing {unit}", "tribe": tribe, "player": village["player"]}
        _set_input(field.first, count)
        if form is None:
            form = field.first.locator("xpath=ancestor::form[1]")
    x_box = form.locator('input[name="x"], input[name="xCoord"]')
    y_box = form.locator('input[name="y"], input[name="yCoord"]')
    if x_box.count() == 0 or y_box.count() == 0:
        return {"ok": False, "reason": "coordinates missing", "tribe": tribe}
    _set_input(x_box.first, int(x))
    _set_input(y_box.first, int(y))
    attack = form.locator('input[name="eventType"][value="3"]')
    if attack.count():
        attack.first.check()
    submit = form.locator("button#btn_ok, button.green, button[type=submit]")
    if submit.count() == 0:
        return {"ok": False, "reason": "send button missing", "tribe": tribe}
    if not _click_locator(submit.first):
        return {"ok": False, "reason": "send click missed", "tribe": tribe}
    page.wait_for_timeout(800)
    confirm = page.locator("button#confirmSendTroops")
    if confirm.count() == 0:
        confirm = page.locator("button.rallyPointConfirm")
    if confirm.count() == 0:
        for _ in range(10):
            page.wait_for_timeout(400)
            confirm = page.locator("button#confirmSendTroops")
            if confirm.count() == 0:
                confirm = page.locator("button.rallyPointConfirm")
            if confirm.count() > 0:
                break
    if confirm.count() == 0:
        return {"ok": False, "reason": "confirm missing", "tribe": tribe}
    shown = page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
    compact = (
        str(shown)
        .replace(" ", "")
        .replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    for mark in ("\u200e", "\u200f", "\u202a", "\u202b", "\u202c", "\u202d", "\u202e"):
        compact = compact.replace(mark, "")
    wanted = f"{int(x)}|{int(y)}"
    if wanted not in compact:
        return {"ok": False, "reason": f"confirm target is not {wanted}", "tribe": tribe}
    duration = confirm_duration(page)
    if dry_run:
        return {"ok": True, "dry": True, "duration": duration, "tribe": tribe, "units": units, "player": village["player"]}
    if not _click_locator(confirm.first):
        # The click can raise after the confirm went through (slow navigation, detached
        # button). Live 2026-12-22: 74|-67 logged "confirm click missed" at ~07:42, the wave
        # landed 09:47, and the next check sent a second 67 t4 + 1 t6 wave (landed 09:52).
        # Trust the rally-point movements before calling it a miss.
        sent = outgoing_raid_to(page, village_id, x, y)
        if sent:
            print(f"farm clear confirm click missed but raid to {int(x)}|{int(y)} is on the way; counted as sent", flush=True)
            return {
                "ok": True,
                "tribe": tribe,
                "units": units,
                "decision": decision,
                "player": village["player"],
                "duration": duration,
                "verified_movements": True,
            }
        return {"ok": False, "reason": "confirm click missed", "tribe": tribe, "units": units, "movements_read": sent is not None}
    for _ in range(8):
        page.wait_for_timeout(500)
        try:
            if confirm.count() == 0 or not confirm.first.is_visible():
                break
        except Exception:
            break
    try:
        if confirm.count() and confirm.first.is_visible():
            return {"ok": False, "reason": "still on confirm", "tribe": tribe}
    except Exception:
        pass
    error = page.locator(".error, .errorMessage")
    if error.count():
        try:
            visible = error.first.is_visible()
        except Exception:
            visible = False
        if visible:
            text = (error.first.inner_text() or "").strip()
            if text:
                return {"ok": False, "reason": text[:120], "tribe": tribe}
    return {
        "ok": True,
        "tribe": tribe,
        "units": units,
        "decision": decision,
        "village_name": village["name"],
        "player": village["player"],
        "duration": duration,
    }


def low_attack_single_active_rows(farm_lists: list, tribes: dict) -> list[dict]:
    """Patrol invariant: active rows with a low-attack unit (attack < 60) at count 1 must be 0."""
    from travian.modules.troop_gateway import low_attack_single_violations
    return [
        row for row in low_attack_single_violations(farm_lists, tribes)
        if row.get("active") is not False
    ]


def tier_mixed_active_inactive_lists(
    farm_lists: list,
    slots: list,
    *,
    kinds: dict | None = None,
    rules_state: dict | None = None,
) -> list[dict]:
    """Patrol invariant: no non-oasis raidable list may have mixed active/inactive rows due to tiering."""
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list, row_key
    from travian.modules.farm_tier import SHORTAGE_CLOSE_REASON

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    closed_lists = (rules_state or {}).get("closed_lists") or {}
    closed_rows = (rules_state or {}).get("closed") or {}
    rows_by_lid: dict[str, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(str(sl["list_id"]), []).append(sl)

    violations: list[dict] = []
    for fl in farm_lists or []:
        lid = str(fl.get("id"))
        if lid in disabled or is_holding_list_name(fl.get("name")):
            continue
        rs = rows_by_lid.get(lid) or []
        if not rs:
            continue
        if ((kinds[lid] == "oasis") if (kinds and lid in kinds) else is_oasis_list(fl, rs)):
            continue
        active_rows = [s for s in rs if s.get("active")]
        shortage_inactive = [
            s for s in rs
            if not s.get("active")
            and (
                str((closed_lists.get(lid) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON
                or str((closed_rows.get(row_key(s)) or {}).get("reason") or "") == SHORTAGE_CLOSE_REASON
            )
        ]
        if active_rows and shortage_inactive:
            violations.append({
                "list_id": lid,
                "list_name": str(fl.get("name") or lid),
                "village_id": fl.get("village_id"),
                "active_count": len(active_rows),
                "shortage_inactive_count": len(shortage_inactive),
            })
    return violations


def conquered_active_farm_rows(
    farm_lists: list,
    slots: list,
    *,
    policy=None,
    kinds: dict | None = None,
) -> list[dict]:
    """Patrol invariant: no conquered-active target may be active on any farm list."""
    from travian.modules.target_admission import load_policy, non_oasis_lists

    pol = policy if policy is not None else load_policy()
    managed = non_oasis_lists(farm_lists or [], slots or [], kinds)
    violations: list[dict] = []
    for sl in slots or []:
        if not sl.get("active"):
            continue
        lid = sl.get("list_id")
        try:
            lid_i = int(lid)
        except (TypeError, ValueError):
            continue
        if lid_i not in managed:
            continue
        d = pol.slot(sl, "keep")
        if d.blocked and d.reason == "conquered_active_owner":
            violations.append({
                "list_id": str(lid_i),
                "list_name": str(managed[lid_i].get("name") or lid_i),
                "x": sl.get("x"),
                "y": sl.get("y"),
                "reason": d.reason,
                "detail": d.detail,
            })
    return violations


def oasis_animals_active_without_clear(
    farm_lists: list,
    slots: list,
    *,
    oasis_cache_db=None,
    rules_state: dict | None = None,
    kinds: dict | None = None,
    now: float | None = None,
) -> list[dict]:
    """Patrol invariant: no active oasis row with animals in oasis_cache may lack a clearing record."""
    import json as _json
    import sqlite3 as _sqlite3
    from pathlib import Path as _Path
    from travian.config import SERVER as _PATROL_SERVER
    from travian.modules import oasis_cache as _oc
    from travian.modules.farm_rules import (
        _clearing_wave_row_key, disabled_farm_list_ids, is_oasis_list, row_key,
    )

    import time as _time
    now = _time.time() if now is None else float(now)
    db_path = _Path(oasis_cache_db) if oasis_cache_db is not None else _oc.DB_PATH
    if not db_path.exists():
        return []
    animals_by_xy: dict[tuple[int, int], dict] = {}
    conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    try:
        for x, y, data_json in conn.execute(
            "SELECT x, y, data_json FROM oasis_cache WHERE server=?",
            (str(_PATROL_SERVER),),
        ):
            try:
                data = _json.loads(data_json) if isinstance(data_json, str) else {}
            except Exception:
                data = {}
            anim = {k: int(v or 0) for k, v in (data.get("animals") or {}).items() if int(v or 0) > 0}
            if anim:
                animals_by_xy[(int(x), int(y))] = anim
    finally:
        conn.close()

    if not animals_by_xy:
        return []

    clearing_coords: set[tuple[int, int]] = set()
    clearing_keys: set[str] = set()
    for wk, wave in ((rules_state or {}).get("clearing_waves") or {}).items():
        if not isinstance(wave, dict):
            continue
        rk = _clearing_wave_row_key(wk, wave) or str(wk or "")
        for cand in (rk, str(wk or "")):
            if not cand:
                continue
            clearing_keys.add(str(cand))
            parts = str(cand).split(":")
            if len(parts) == 3:
                try:
                    clearing_coords.add((int(parts[1]), int(parts[2])))
                except ValueError:
                    pass
        if False:
            parts = []
            if len(parts) == 3:
                try:
                    clearing_coords.add((int(parts[1]), int(parts[2])))
                except ValueError:
                    pass

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    rows_by_lid: dict[str, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(str(sl["list_id"]), []).append(sl)
    oasis_lids: set[str] = set()
    list_names: dict[str, str] = {}
    for fl in farm_lists or []:
        lid = str(fl.get("id"))
        list_names[lid] = str(fl.get("name") or lid)
        if lid in disabled:
            continue
        if ((kinds[lid] == "oasis") if (kinds and lid in kinds) else is_oasis_list(fl, rows_by_lid.get(lid) or [])):
            oasis_lids.add(lid)

    violations: list[dict] = []
    for sl in slots or []:
        if not sl.get("active"):
            continue
        lid = str(sl.get("list_id"))
        if lid not in oasis_lids or sl.get("x") is None or sl.get("y") is None:
            continue
        xy = (int(sl["x"]), int(sl["y"]))
        anim = animals_by_xy.get(xy)
        if not anim:
            continue
        rk = row_key(sl)
        if rk in clearing_keys or xy in clearing_coords:
            continue
        violations.append({
            "list_id": lid,
            "list_name": list_names.get(lid, lid),
            "x": xy[0],
            "y": xy[1],
            "animals": anim,
        })
    return violations


def mixed_non_oasis_lists(
    farm_lists: list,
    slots: list,
    *,
    kinds: dict | None = None,
) -> list[dict]:
    """Patrol invariant: no non-oasis raidable list may mix active and inactive rows."""
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    rows_by_lid: dict[str, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(str(sl["list_id"]), []).append(sl)

    violations: list[dict] = []
    for fl in farm_lists or []:
        lid = str(fl.get("id"))
        if lid in disabled or is_holding_list_name(fl.get("name")):
            continue
        rs = rows_by_lid.get(lid) or []
        if not rs:
            continue
        if ((kinds[lid] == "oasis") if (kinds and lid in kinds) else is_oasis_list(fl, rs)):
            continue
        act = sum(1 for s in rs if s.get("active"))
        inact = len(rs) - act
        if act > 0 and inact > 0:
            violations.append({
                "list_id": lid,
                "list_name": str(fl.get("name") or lid),
                "village_id": fl.get("village_id"),
                "active_count": act,
                "inactive_count": inact,
            })
    return violations


def stalled_clear_queue_entries(
    farm_lists: list,
    rules_state: dict | None,
    home_by_vid: dict[int, dict[str, int]],
    *,
    now: float | None = None,
    min_age_seconds: float = 900.0,
) -> list[dict]:
    """Patrol invariant: no clear_queue entry may remain unattempted > 15 min when home troops exist."""
    from travian.modules.farm_rules import disabled_farm_list_ids

    import time as _time
    ts = _time.time() if now is None else float(now)
    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    vid_by_lid = {
        str(fl.get("id")): fl.get("village_id")
        for fl in (farm_lists or [])
        if fl.get("id") is not None
    }
    queue = (rules_state or {}).get("clear_queue") or {}
    violations: list[dict] = []
    for key, entry in queue.items():
        if not isinstance(entry, dict):
            continue
        lid = str(entry.get("list_id") or str(key).split(":", 1)[0])
        if lid in disabled:
            continue
        if float(entry.get("attempted_at") or 0) > 0:
            continue
        queued_at = float(entry.get("queued_at") or 0)
        if queued_at <= 0 or (ts - queued_at) <= min_age_seconds:
            continue
        vid = vid_by_lid.get(lid)
        if vid is None:
            continue
        home = home_by_vid.get(int(vid)) or {}
        if sum(int(v or 0) for v in home.values()) <= 0:
            continue
        violations.append({
            "key": str(key),
            "list_id": lid,
            "village_id": int(vid),
            "age_min": round((ts - queued_at) / 60.0, 1),
            "was_active": bool(entry.get("was_active")),
        })
    violations.sort(key=lambda v: (-v["age_min"], v["key"]))
    return violations


def stuck_full_bag_rows(
    farm_lists: list,
    slots: list,
    home_by_vid: dict[int, dict[str, int]],
    *,
    kinds: dict | None = None,
    min_ratio: float = 0.95,
) -> list[dict]:
    """Patrol invariant: active full-bag non-oasis rows must be upsized when home troops exist."""
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    fl_by_lid = {str(fl.get("id")): fl for fl in (farm_lists or []) if fl.get("id") is not None}
    violations: list[dict] = []
    for sl in slots or []:
        if not sl.get("active"):
            continue
        lid = str(sl.get("list_id") or "")
        if lid in disabled:
            continue
        fl = fl_by_lid.get(lid) or {}
        if is_holding_list_name(fl.get("name")):
            continue
        if ((kinds[lid] == "oasis") if (kinds and lid in kinds) else is_oasis_list(fl, [sl])):
            continue
        haul = sl.get("last_raid_haul")
        bmax = sl.get("last_raid_booty_max")
        try:
            haul_f = float(haul) if haul is not None else -1.0
            bmax_f = float(bmax) if bmax is not None else 0.0
        except (TypeError, ValueError):
            continue
        if bmax_f <= 0 or haul_f < bmax_f * min_ratio:
            continue
        vid = fl.get("village_id")
        if vid is None:
            continue
        home = home_by_vid.get(int(vid)) or {}
        troops = {u: int(n or 0) for u, n in (sl.get("troops") or {}).items() if int(n or 0) > 0}
        if not troops:
            continue
        if not any(int(home.get(u, 0) or 0) > 0 for u in troops):
            continue
        violations.append({
            "list_id": lid,
            "village_id": int(vid),
            "xy": f"{sl.get('x')}|{sl.get('y')}",
            "troops": troops,
            "last_raid": f"{int(haul_f)}/{int(bmax_f)}",
        })
    return violations


def unadmitted_scouted_lootable_targets(
    farm_lists: list,
    slots: list,
    targets: list[dict],
    own_coords: list[tuple[int, int]],
    *,
    locked_player_ids: set[int] | tuple[int, ...] = (),
    max_distance: float = 100.0,
) -> list[dict]:
    """Patrol invariant: scouted lootable targets (incl. Natars, excl. conquered living players) must be on a list."""
    import json as _json
    import math as _math
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list
    from travian.modules.farm_manager import _is_natar_target

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    fl_by_lid = {str(fl.get("id")): fl for fl in (farm_lists or []) if fl.get("id") is not None}
    on_list: set[tuple[int, int]] = set()
    for sl in slots or []:
        lid = str(sl.get("list_id") or "")
        if lid in disabled:
            continue
        fl = fl_by_lid.get(lid) or {}
        if is_holding_list_name(fl.get("name")) or is_oasis_list(fl, [sl]):
            continue
        if sl.get("x") is not None and sl.get("y") is not None:
            on_list.add((int(sl["x"]), int(sl["y"])))

    locked = set(locked_player_ids or ())
    violations: list[dict] = []
    for d in targets or []:
        if str(d.get("state") or "") != "scouted_ready":
            continue
        if d.get("alliance_id") == 19 or d.get("player_id") in locked or d.get("has_defenders"):
            continue
        if not d.get("last_scout_at"):
            continue
        is_natar = _is_natar_target(d.get("player_id"), d.get("player_name"))
        if not is_natar:
            if (d.get("inactive_days") or 0) < 3 or (d.get("population") or 0) < 10:
                continue
        if (
            d.get("wall_level") is None or int(d.get("wall_level")) != 0
            or (d.get("residence_level") or 0) != 0
            or (d.get("palace_level") or 0) != 0
            or (d.get("command_center_level") or 0) != 0
        ):
            continue
        fr = str(d.get("fail_reason") or "")
        if any(tok in fr for tok in ("raid_red_sword", "raid_yellow_sword", "zero_haul_cranny", "player_troop_lockout")):
            continue
        try:
            rj = _json.loads(d["resources_json"]) if isinstance(d.get("resources_json"), str) else (d.get("resources_json") or {})
        except Exception:
            rj = {}
        mx = max(int(rj.get(k) or 0) for k in ("wood", "clay", "iron", "crop"))
        cr = int(rj.get("cranny") or 0)
        loot = int(rj.get("lootable") if rj.get("lootable") is not None else sum(max(0, int(rj.get(k) or 0) - cr) for k in ("wood", "clay", "iron", "crop")))
        if mx <= cr or loot <= 0:
            continue
        xy = (int(d["x"]), int(d["y"]))
        if xy in on_list:
            continue
        if own_coords:
            dist = min(_math.hypot(min(abs(xy[0] - ox), 401 - abs(xy[0] - ox)), min(abs(xy[1] - oy), 401 - abs(xy[1] - oy))) for ox, oy in own_coords)
            if dist > max_distance:
                continue
        violations.append({
            "xy": f"{xy[0]}|{xy[1]}",
            "player_name": d.get("player_name"),
            "is_natar": is_natar,
            "lootable": loot,
        })
    return violations


def fitting_closed_non_oasis_lists(
    farm_lists: list,
    slots: list,
    home_by_vid: dict[int, dict[str, int]],
    *,
    kinds: dict | None = None,
) -> list[dict]:
    """Patrol invariant: no closed non-oasis raidable list should stay closed when spare home troops cover it."""
    from travian.modules.farm_rules import disabled_farm_list_ids, is_holding_list_name, is_oasis_list

    disabled = {str(x) for x in disabled_farm_list_ids(farm_lists or [])}
    rows_by_lid: dict[str, list[dict]] = {}
    for sl in slots or []:
        if sl.get("list_id") is not None:
            rows_by_lid.setdefault(str(sl["list_id"]), []).append(sl)

    used_by_vid: dict[int, dict[str, int]] = {}
    closed_candidates: list[tuple[int, dict, dict[str, int]]] = []
    for fl in farm_lists or []:
        lid = str(fl.get("id"))
        vid = fl.get("village_id")
        if lid in disabled or vid is None or is_holding_list_name(fl.get("name")):
            continue
        rs = rows_by_lid.get(lid) or []
        if not rs:
            continue
        is_oa = (kinds[lid] == "oasis") if (kinds and lid in kinds) else is_oasis_list(fl, rs)
        dem: dict[str, int] = {}
        act = 0
        for s in rs:
            if s.get("active"):
                act += 1
            for u, n in (s.get("troops") or {}).items():
                if int(n or 0) > 0:
                    dem[u] = dem.get(u, 0) + int(n)
                    if s.get("active"):
                        u_map = used_by_vid.setdefault(int(vid), {})
                        u_map[u] = u_map.get(u, 0) + int(n)
        if (not is_oa) and act == 0 and dem:
            closed_candidates.append((int(vid), fl, dem))

    violations: list[dict] = []
    for vid, fl, dem in closed_candidates:
        home = home_by_vid.get(vid) or {}
        used = used_by_vid.get(vid) or {}
        spare = {u: max(0, int(home.get(u, 0)) - int(used.get(u, 0))) for u in dem}
        if all(spare.get(u, 0) >= n for u, n in dem.items()):
            violations.append({
                "list_id": str(fl.get("id")),
                "list_name": str(fl.get("name") or fl.get("id")),
                "village_id": vid,
                "round_demand": dem,
                "spare_home": spare,
            })
    return violations
