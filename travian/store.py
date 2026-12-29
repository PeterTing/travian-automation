"""Shared bot config: allow-list, automations, per-chat notifications, clocks."""

import copy
import json
import os
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "bot_config.json"
LEGACY_OFFSET = ROOT / ".store"

EMPTY_FLAGS = {
    "incoming": False,
    "storage": False,
    "farm_list": False,
    "build": False,
    "adventure": False,
    "tasks": False,
    "dead_farm": False,
}

DEFAULTS = {
    "allow_chat_ids": [],
    "automations": {
        "farm_list": {
            "enabled": False,
            "interval_min": 600,
            "interval_max": 900,
            "last_sent": {},
            "next_due": {},
            "rules": {},
            "send_notes": {},
            "patrol": {
                "enabled": True,
                "count": 200,
                "unit": None,
                "tribe": None,
                "sent": {},
                "failed": {},
            },
        },
        "build": {
            "enabled": False,
            "interval_min": 60,
            "interval_max": 180,
            "preset": "settler",
            "cursor": {"line": 0, "progress": 0},
            "watch_video": False,
            "use_inventory": False,
        },
        "adventure": {"enabled": False, "interval_min": 600, "interval_max": 900},
        "tasks": {
            "enabled": False,
            "daily_enabled": False,
            "interval_min": 600,
            "interval_max": 900,
        },
        "report_collector": {"enabled": True, "interval_min": 120, "interval_max": 180},
        "oasis_clear": {"enabled": True, "interval_min": 5, "interval_max": 10},
        "farm_trim": {"enabled": True, "interval_min": 5, "interval_max": 10},
        "dead_farm": {
            "enabled": False,
            "interval_min": 1800,
            "interval_max": 3600,
        },
    },
    "params": {
        "farm": {
            "send_earliest_sec": 600,
            "send_latest_sec": 640,
            "send_hard_sec": 650,
            "reopen_headroom": 0.005,
            "clear_steady_margin": 0.0,
            "stage2_max_loss_rate": 0.30,
            "disabled_villages": "",
        },
        "dead_farm": {
            "enabled": False,
            "inactive_days": 3,
            "max_distance": 100.0,
            "min_population": 10,
            "max_population": 0,
            "excluded_alliances": "",
            "excluded_players": "",
            "pending_list_name": "auto-dead-pending",
            "failed_list_name": "auto-dead-failed",
            "rescout_cooldown_hours": 24.0,
            "min_efficiency_ratio": 1.05,
            "efficiency_buckets": "1-10,10-20,20+",
            "haul_window_hours": 24.0,
            "map_radius": 200,
            "raid_villages": "",
            "scout_villages": "",
            "probe_list_name": "auto-dead-probe",
            "probe_min_raids": 2,
            "world_speed": 1.0,
            "troop_speed_multiplier": 1.0,
            "wave_interval_minutes": 60.0,
            "max_zero_loss_rate": 0.30,
            "dry_run": True,
        },
    },
    "notifications": {},
    "clocks": {},
    "conditions": {},
    "update_id": None,
}

_lock = threading.Lock()


def _legacy_update_id():
    if not LEGACY_OFFSET.is_file():
        return None
    for line in LEGACY_OFFSET.read_text().splitlines():
        if line.startswith("update_id="):
            value = line.split("=", 1)[1].strip()
            return int(value) if value.isdigit() else None
    return None


def _merge(saved: dict) -> dict:
    data = copy.deepcopy(DEFAULTS)
    data["allow_chat_ids"] = [str(item) for item in saved.get("allow_chat_ids", [])]
    env_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if env_chat and env_chat not in data["allow_chat_ids"]:
        data["allow_chat_ids"].append(env_chat)
    for name, defaults in DEFAULTS["automations"].items():
        current = dict(defaults)
        current.update(saved.get("automations", {}).get(name) or {})
        if "cursor" in defaults:
            cursor = current.get("cursor") or {}
            current["cursor"] = {
                "line": int(cursor.get("line") or 0),
                "progress": int(cursor.get("progress") or 0),
            }
        if "last_sent" in defaults:
            raw = current.get("last_sent") or {}
            current["last_sent"] = {
                str(key): float(value)
                for key, value in raw.items()
                if value is not None
            }
        if "next_due" in defaults:
            raw_due = current.get("next_due") or {}
            current["next_due"] = {
                str(key): float(value)
                for key, value in raw_due.items()
                if value is not None
            }
        if name == "farm_list":
            if not isinstance(current.get("rules"), dict):
                current["rules"] = {}
            if not isinstance(current.get("send_notes"), dict):
                current["send_notes"] = {}
            base_patrol = {
                "enabled": True,
                "count": 200,
                "unit": None,
                "tribe": None,
                "sent": {},
                "failed": {},
            }
            saved_patrol = current.get("patrol") or {}
            if isinstance(saved_patrol, dict):
                base_patrol.update(saved_patrol)
            try:
                base_patrol["count"] = max(1, int(base_patrol.get("count") or 200))
            except (TypeError, ValueError):
                base_patrol["count"] = 200
            base_patrol["sent"] = dict(base_patrol.get("sent") or {})
            base_patrol["failed"] = dict(base_patrol.get("failed") or {})
            current["patrol"] = base_patrol
        data["automations"][name] = current
    saved_params = saved.get("params") or {}
    if isinstance(saved_params, dict):
        for section, defaults in DEFAULTS["params"].items():
            merged_section = dict(defaults)
            saved_section = saved_params.get(section)
            if isinstance(saved_section, dict):
                merged_section.update(saved_section)
            data["params"][section] = merged_section
    data["notifications"] = {
        str(chat_id): {**EMPTY_FLAGS, **(flags or {})}
        for chat_id, flags in (saved.get("notifications") or {}).items()
    }
    data["clocks"] = dict(saved.get("clocks") or {})
    data["conditions"] = {
        str(chat_id): dict(values or {})
        for chat_id, values in (saved.get("conditions") or {}).items()
    }
    data["update_id"] = saved.get("update_id")
    if data["update_id"] is None:
        data["update_id"] = _legacy_update_id()
    return data


def _read() -> dict:
    if not PATH.is_file():
        return _merge({})
    try:
        return _merge(json.loads(PATH.read_text()))
    except (OSError, json.JSONDecodeError):
        return _merge({})


def _write(data: dict) -> None:
    """Write a temp file and swap it in, so a crash never leaves half a config."""
    temp = PATH.with_name(PATH.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(temp, PATH)


_cache = _read()
_write(_cache)


def resolve(data: dict | None = None) -> dict:
    """Return config with defaults filled in."""
    if data is None:
        return load()
    return _merge(data)


def load() -> dict:
    with _lock:
        return copy.deepcopy(_cache)


def update(mutator) -> dict:
    with _lock:
        mutator(_cache)
        _cache.update(_merge(_cache))
        _write(_cache)
        return copy.deepcopy(_cache)


def allow_chat(chat_id) -> None:
    chat_id = str(chat_id)
    if not chat_id:
        return

    def mutate(config):
        ids = [str(item) for item in config["allow_chat_ids"]]
        if chat_id not in ids:
            ids.append(chat_id)
        config["allow_chat_ids"] = ids

    update(mutate)


def allowed(chat_id, data: dict | None = None) -> bool:
    config = data if data is not None else load()
    return str(chat_id) in {str(item) for item in config["allow_chat_ids"]}


def flags(data: dict, chat_id) -> dict:
    return {**EMPTY_FLAGS, **(data["notifications"].get(str(chat_id)) or {})}
