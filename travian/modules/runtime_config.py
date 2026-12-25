"""Unified typed runtime parameter registry and Telegram configuration interface.

Covers ALL existing bot features (oasis/farm rules, intervals, patrol/clearing,
build, adventure, tasks) AND dead-farm discovery/scouting parameters.
Persists exclusively into bot_config.json via travian.store.update() — never
touches .env or credentials/secrets.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Callable

from travian.keyboard import button, with_home
from travian.store import load as store_load, update as store_update

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("farm", "綠洲與羊單"),
    ("patrol", "清兵設定"),
    ("auto", "其他自動化"),
    ("dead_farm", "死羊偵察與羊單"),
)

_BUCKET_TOKEN_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?)|\+)\s*$")


@dataclass(frozen=True)
class ParamSpec:
    key: str
    category: str
    kind: str  # "bool" | "int" | "float" | "str" | "csv" | "buckets"
    path: tuple[str, ...]
    default: Any
    label: str
    min_value: float | None = None
    max_value: float | None = None
    choices: tuple[str, ...] | None = None


PARAM_SPECS: tuple[ParamSpec, ...] = (
    # --- Farm & Oasis rules ---
    ParamSpec("farm.enabled", "farm", "bool", ("automations", "farm_list", "enabled"), False, "羊單自動化開關"),
    ParamSpec("farm.interval_min", "farm", "int", ("automations", "farm_list", "interval_min"), 600, "羊單排程最小間隔(秒)", 60, 7200),
    ParamSpec("farm.interval_max", "farm", "int", ("automations", "farm_list", "interval_max"), 900, "羊單排程最大間隔(秒)", 60, 7200),
    ParamSpec("farm.send_earliest_sec", "farm", "int", ("params", "farm", "send_earliest_sec"), 600, "每列最早送出間隔(秒)", 300, 900),
    ParamSpec("farm.send_latest_sec", "farm", "int", ("params", "farm", "send_latest_sec"), 640, "每列目標最晚送出(秒)", 300, 900),
    ParamSpec("farm.send_hard_sec", "farm", "int", ("params", "farm", "send_hard_sec"), 650, "每列強制送出上限(秒)", 300, 900),
    ParamSpec("farm.reopen_headroom", "farm", "float", ("params", "farm", "reopen_headroom"), 0.005, "開列預留比例", 0.0, 0.5),
    ParamSpec("farm.clear_steady_margin", "farm", "float", ("params", "farm", "clear_steady_margin"), 0.0, "清兵穩態保留比例", 0.0, 0.5),
    ParamSpec("farm.stage2_max_loss_rate", "farm", "float", ("params", "farm", "stage2_max_loss_rate"), 0.30, "綠洲第二波最大損失率", 0.01, 0.49),
    ParamSpec("farm.disabled_villages", "farm", "csv", ("params", "farm", "disabled_villages"), "", "停用羊單自動化的村莊(村名或ID，逗號分隔；停用列不刪除)"),
    # --- Patrol / Clearing ---
    ParamSpec("patrol.enabled", "patrol", "bool", ("automations", "farm_list", "patrol", "enabled"), True, "自動清兵開關"),
    ParamSpec("patrol.count", "patrol", "int", ("automations", "farm_list", "patrol", "count"), 200, "清兵基準數量", 1, 5000),
    # --- Other Automations ---
    ParamSpec("build.enabled", "auto", "bool", ("automations", "build", "enabled"), False, "建築自動化開關"),
    ParamSpec("build.interval_min", "auto", "int", ("automations", "build", "interval_min"), 60, "建築最小間隔(秒)", 30, 7200),
    ParamSpec("build.interval_max", "auto", "int", ("automations", "build", "interval_max"), 180, "建築最大間隔(秒)", 30, 7200),
    ParamSpec("build.preset", "auto", "str", ("automations", "build", "preset"), "settler", "建築預設模板"),
    ParamSpec("build.watch_video", "auto", "bool", ("automations", "build", "watch_video"), False, "建築看廣告加速"),
    ParamSpec("build.use_inventory", "auto", "bool", ("automations", "build", "use_inventory"), False, "建築使用背包資源"),
    ParamSpec("adventure.enabled", "auto", "bool", ("automations", "adventure", "enabled"), False, "冒險自動化開關"),
    ParamSpec("adventure.interval_min", "auto", "int", ("automations", "adventure", "interval_min"), 600, "冒險最小間隔(秒)", 60, 7200),
    ParamSpec("adventure.interval_max", "auto", "int", ("automations", "adventure", "interval_max"), 900, "冒險最大間隔(秒)", 60, 7200),
    ParamSpec("tasks.enabled", "auto", "bool", ("automations", "tasks", "enabled"), False, "任務自動化開關"),
    ParamSpec("tasks.daily_enabled", "auto", "bool", ("automations", "tasks", "daily_enabled"), False, "每日任務開關"),
    ParamSpec("tasks.interval_min", "auto", "int", ("automations", "tasks", "interval_min"), 600, "任務最小間隔(秒)", 60, 7200),
    ParamSpec("tasks.interval_max", "auto", "int", ("automations", "tasks", "interval_max"), 900, "任務最大間隔(秒)", 60, 7200),
    # --- Dead-Farm Auto ---
    ParamSpec("dead_farm.enabled", "dead_farm", "bool", ("params", "dead_farm", "enabled"), False, "死羊自動流程開關"),
    ParamSpec("dead_farm.inactive_days", "dead_farm", "int", ("params", "dead_farm", "inactive_days"), 3, "連續無成長天數", 2, 30),
    ParamSpec("dead_farm.max_distance", "dead_farm", "float", ("params", "dead_farm", "max_distance"), 100.0, "最大搜尋距離(格)", 1.0, 400.0),
    ParamSpec("dead_farm.min_population", "dead_farm", "int", ("params", "dead_farm", "min_population"), 10, "最小村莊人口", 1, 2000),
    ParamSpec("dead_farm.max_population", "dead_farm", "int", ("params", "dead_farm", "max_population"), 0, "最大村莊人口(0不限)", 0, 5000),
    ParamSpec("dead_farm.excluded_alliances", "dead_farm", "csv", ("params", "dead_farm", "excluded_alliances"), "", "排除聯盟(逗號分隔)"),
    ParamSpec("dead_farm.excluded_players", "dead_farm", "csv", ("params", "dead_farm", "excluded_players"), "", "排除玩家(逗號分隔)"),
    ParamSpec("dead_farm.pending_list_name", "dead_farm", "str", ("params", "dead_farm", "pending_list_name"), "auto-dead-waiting", "等待啟動羊單名"),
    ParamSpec("dead_farm.failed_list_name", "dead_farm", "str", ("params", "dead_farm", "failed_list_name"), "auto-dead-failed", "偵察失敗停用清單名"),
    ParamSpec("dead_farm.rescout_cooldown_hours", "dead_farm", "float", ("params", "dead_farm", "rescout_cooldown_hours"), 24.0, "偵察失敗重偵冷卻(小時)", 1.0, 720.0),
    ParamSpec("dead_farm.min_efficiency_ratio", "dead_farm", "float", ("params", "dead_farm", "min_efficiency_ratio"), 1.05, "最低效率比(>1高於米耗)", 1.0, 100.0),
    ParamSpec("dead_farm.efficiency_buckets", "dead_farm", "buckets", ("params", "dead_farm", "efficiency_buckets"), "1-10,10-20,20+", "效率分層羊單區間"),
    ParamSpec("dead_farm.haul_window_hours", "dead_farm", "float", ("params", "dead_farm", "haul_window_hours"), 24.0, "掠奪統計滾動視窗(小時)", 1.0, 168.0),
    ParamSpec("dead_farm.map_radius", "dead_farm", "int", ("params", "dead_farm", "map_radius"), 200, "地圖半徑(預設200)", 100, 400),
    ParamSpec("dead_farm.raid_villages", "dead_farm", "raid_pairs", ("params", "dead_farm", "raid_villages"), "", "自動加死羊村莊(08:12,09:09 或 08,09)"),
    ParamSpec("dead_farm.scout_villages", "dead_farm", "csv", ("params", "dead_farm", "scout_villages"), "", "指定偵察村莊(村名或ID，逗號分隔)"),
    ParamSpec("dead_farm.probe_list_name", "dead_farm", "str", ("params", "dead_farm", "probe_list_name"), "auto-dead-probe", "實測效率羊單名"),
    ParamSpec("dead_farm.probe_min_raids", "dead_farm", "int", ("params", "dead_farm", "probe_min_raids"), 2, "實測分級所需掠奪次數", 1, 20),
    ParamSpec("dead_farm.max_probe_wave_troops", "dead_farm", "int", ("params", "dead_farm", "max_probe_wave_troops"), 50, "實測單波上限兵力", 2, 500),
    ParamSpec("dead_farm.max_wave_troops", "dead_farm", "int", ("params", "dead_farm", "max_wave_troops"), 100, "正式單波上限兵力", 2, 1000),
    ParamSpec("dead_farm.world_speed", "dead_farm", "float", ("params", "dead_farm", "world_speed"), 1.0, "伺服器速度倍率", 1.0, 20.0),
    ParamSpec("dead_farm.troop_speed_multiplier", "dead_farm", "float", ("params", "dead_farm", "troop_speed_multiplier"), 1.0, "行軍速度倍率(含神器)", 0.5, 10.0),
    ParamSpec("dead_farm.wave_interval_minutes", "dead_farm", "float", ("params", "dead_farm", "wave_interval_minutes"), 60.0, "死羊波次間隔(分鐘)", 5.0, 1440.0),
    ParamSpec("dead_farm.max_zero_loss_rate", "dead_farm", "float", ("params", "dead_farm", "max_zero_loss_rate"), 0.30, "死羊零損安全門檻", 0.01, 0.49),
    ParamSpec("dead_farm.dry_run", "dead_farm", "bool", ("params", "dead_farm", "dry_run"), True, "死羊乾跑模式(不實發)"),
    ParamSpec("dead_farm.catapult_enabled", "dead_farm", "bool", ("params", "dead_farm", "catapult_enabled"), False, "投石車拆行宮開關"),
    ParamSpec("dead_farm.catapult_dry_run", "dead_farm", "bool", ("params", "dead_farm", "catapult_dry_run"), False, "投石車乾跑模式(不實發)"),
    ParamSpec("dead_farm.catapult_villages", "dead_farm", "csv", ("params", "dead_farm", "catapult_villages"), "", "投石車出兵村(空=全部有t8的村)"),
    ParamSpec("dead_farm.catapult_max_distance", "dead_farm", "float", ("params", "dead_farm", "catapult_max_distance"), 200.0, "投石車最大距離(格)", 1.0, 400.0),
    ParamSpec("dead_farm.catapult_max_per_cycle", "dead_farm", "int", ("params", "dead_farm", "catapult_max_per_cycle"), 6, "每輪最多投石車波數", 0, 20),
    ParamSpec("dead_farm.catapult_cooldown_hours", "dead_farm", "float", ("params", "dead_farm", "catapult_cooldown_hours"), 24.0, "同目標投石車冷卻(小時)", 1.0, 168.0),
    ParamSpec("dead_farm.catapult_max_intel_age_hours", "dead_farm", "float", ("params", "dead_farm", "catapult_max_intel_age_hours"), 24.0, "投石車防禦偵查情報有效上限(小時)", 1.0, 168.0),
    ParamSpec("dead_farm.catapult_excluded_alliances", "dead_farm", "csv", ("params", "dead_farm", "catapult_excluded_alliances"), "", "禁止投石車聯盟(ASI/KOALA永遠禁止)"),
    ParamSpec("dead_farm.catapult_allowed_alliances", "dead_farm", "csv", ("params", "dead_farm", "catapult_allowed_alliances"), "", "允許投石車聯盟(空=非禁皆可)"),
    ParamSpec("dead_farm.optimize_manual_lists", "dead_farm", "bool", ("params", "dead_farm", "optimize_manual_lists"), True, "既有手動羊單自動最佳化開關"),
    ParamSpec("dead_farm.manual_max_actions_per_cycle", "dead_farm", "int", ("params", "dead_farm", "manual_max_actions_per_cycle"), 150, "手動羊單每輪最大調整數", 0, 500),
)

SPECS_BY_KEY: dict[str, ParamSpec] = {spec.key: spec for spec in PARAM_SPECS}
CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)


def default_params_block() -> dict:
    """Return default nested dict for config['params']."""
    block: dict[str, dict] = {}
    for spec in PARAM_SPECS:
        if spec.path[0] == "params":
            section = block.setdefault(spec.path[1], {})
            section[spec.path[2]] = spec.default
    return block


def parse_efficiency_buckets(raw: str) -> list[tuple[float, float | None]]:
    """Parse bucket spec like '1-10,10-20,20+' into [(1.0, 10.0), (10.0, 20.0), (20.0, None)]."""
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("efficiency_buckets cannot be empty (example: 1-10,10-20,20+)")
    parsed: list[tuple[float, float | None]] = []
    for tok in tokens:
        match = _BUCKET_TOKEN_RE.match(tok)
        if not match:
            raise ValueError(f"Invalid bucket token {tok!r}; expected e.g. '1-10' or '20+'")
        lo = float(match.group(1))
        hi = float(match.group(2)) if match.group(2) is not None else None
        if lo < 0:
            raise ValueError("Bucket lower bound must be >= 0")
        if hi is not None and hi <= lo:
            raise ValueError(f"Bucket upper bound must exceed lower bound in {tok!r}")
        parsed.append((lo, hi))
    return parsed


def _parse_bool(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    text = str(raw).strip().lower()
    if text in {"1", "true", "on", "yes", "y", "開", "開啟"}:
        return True
    if text in {"0", "false", "off", "no", "n", "關", "關閉"}:
        return False
    raise ValueError(f"Expected boolean (on/off/true/false/1/0), got {raw!r}")


def parse_param_value(spec: ParamSpec, raw: Any) -> Any:
    """Validate and coerce raw user input according to ParamSpec."""
    if spec.kind == "bool":
        return _parse_bool(raw)
    if spec.kind == "int":
        try:
            if isinstance(raw, bool):
                raise ValueError("bool is not int")
            val = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{spec.key} expects an integer") from exc
        if spec.min_value is not None and val < spec.min_value:
            raise ValueError(f"{spec.key} must be >= {int(spec.min_value)}")
        if spec.max_value is not None and val > spec.max_value:
            raise ValueError(f"{spec.key} must be <= {int(spec.max_value)}")
        return val
    if spec.kind == "float":
        try:
            if isinstance(raw, bool):
                raise ValueError("bool is not float")
            val = float(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{spec.key} expects a number") from exc
        if spec.min_value is not None and val < spec.min_value:
            raise ValueError(f"{spec.key} must be >= {spec.min_value}")
        if spec.max_value is not None and val > spec.max_value:
            raise ValueError(f"{spec.key} must be <= {spec.max_value}")
        return val
    if spec.kind == "csv":
        text = str(raw).strip()
        if text in {"-", "none", "empty", "clear"}:
            return ""
        items = [part.strip() for part in text.split(",") if part.strip()]
        return ",".join(items)
    if spec.kind == "raid_pairs":
        text = str(raw).strip()
        if text in {"", "-", "none", "empty", "clear"}:
            return ""
        normalized: list[str] = []
        for part in text.split(","):
            tok = part.strip()
            if not tok:
                continue
            if ":" in tok:
                pieces = tok.split(":")
                if len(pieces) != 2 or not pieces[0].strip() or not pieces[1].strip():
                    raise ValueError(f"{spec.key}: invalid entry {tok!r} (use '08' or '08:12')")
                normalized.append(f"{pieces[0].strip()}:{pieces[1].strip()}")
            else:
                normalized.append(tok)
        return ",".join(normalized)
    if spec.kind == "buckets":
        text = str(raw).strip()
        parse_efficiency_buckets(text)
        return ",".join(part.strip() for part in text.split(",") if part.strip())
    text = str(raw).strip()
    if not text:
        raise ValueError(f"{spec.key} cannot be empty")
    if len(text) > 80:
        raise ValueError(f"{spec.key} is too long (max 80 chars)")
    if spec.choices and text not in spec.choices:
        raise ValueError(f"{spec.key} must be one of {', '.join(spec.choices)}")
    return text


def get_param(config: dict, key: str) -> Any:
    if key not in SPECS_BY_KEY:
        raise KeyError(f"Unknown parameter: {key}")
    spec = SPECS_BY_KEY[key]
    node: Any = config
    for part in spec.path:
        if not isinstance(node, dict) or part not in node:
            return spec.default
        node = node[part]
    return node


def _write_path(config: dict, path: tuple[str, ...], value: Any) -> None:
    node = config
    for part in path[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[path[-1]] = value


def _validate_cross_constraints(config: dict) -> None:
    pairs = (
        ("farm.interval_min", "farm.interval_max"),
        ("build.interval_min", "build.interval_max"),
        ("adventure.interval_min", "adventure.interval_max"),
        ("tasks.interval_min", "tasks.interval_max"),
    )
    for lo_key, hi_key in pairs:
        lo = get_param(config, lo_key)
        hi = get_param(config, hi_key)
        if lo > hi:
            raise ValueError(f"{lo_key} ({lo}) cannot exceed {hi_key} ({hi})")

    s_early = get_param(config, "farm.send_earliest_sec")
    s_late = get_param(config, "farm.send_latest_sec")
    s_hard = get_param(config, "farm.send_hard_sec")
    if not (s_early <= s_late <= s_hard):
        raise ValueError(
            f"Must satisfy send_earliest_sec ({s_early}) <= send_latest_sec ({s_late}) <= send_hard_sec ({s_hard})"
        )

    min_pop = get_param(config, "dead_farm.min_population")
    max_pop = get_param(config, "dead_farm.max_population")
    if max_pop > 0 and min_pop > max_pop:
        raise ValueError(f"dead_farm.min_population ({min_pop}) cannot exceed dead_farm.max_population ({max_pop})")


def set_param_in_config(config: dict, key: str, raw_value: Any) -> tuple[Any, Any]:
    """Validate and apply a parameter change to a config dict copy. Returns (old, new)."""
    if key not in SPECS_BY_KEY:
        raise KeyError(f"Unknown parameter: {key}")
    spec = SPECS_BY_KEY[key]
    old_val = get_param(config, key)
    new_val = parse_param_value(spec, raw_value)

    trial = copy.deepcopy(config)
    _write_path(trial, spec.path, new_val)
    _validate_cross_constraints(trial)

    _write_path(config, spec.path, new_val)
    if key == "farm.enabled" and new_val:
        config.setdefault("clocks", {})["farm_list"] = 0
    return old_val, new_val


def format_value(spec: ParamSpec, value: Any) -> str:
    if spec.kind == "bool":
        return "on" if bool(value) else "off"
    if value == "" or value is None:
        return "(空)"
    return str(value)


def params_categories_menu(config: dict) -> dict:
    rows = [[button(f"{label} ({cat})", f"cfg:cat:{cat}")] for cat, label in CATEGORIES]
    text = (
        "⚙️ 參數設定總覽\n"
        "點選分類查看與快速切換，或直接輸入指令：\n"
        "• /config [分類]\n"
        "• /get <key>\n"
        "• /set <key> <value>\n"
        "• /reset <key>"
    )
    return {"type": "menu", "text": text, "buttons": with_home(rows)}


def params_category_menu(config: dict, category: str) -> dict:
    if category not in CATEGORY_LABELS:
        return params_categories_menu(config)
    specs = [spec for spec in PARAM_SPECS if spec.category == category]
    lines = [f"⚙️ {CATEGORY_LABELS[category]} ({category})"]
    rows = []
    for spec in specs:
        val = get_param(config, spec.key)
        lines.append(f"• {spec.key} = {format_value(spec, val)}  ({spec.label})")
        if spec.kind == "bool":
            state = "開" if val else "關"
            rows.append([button(f"{spec.label}：{state}", f"cfg:toggle:{spec.key}")])
    lines.append("\n修改數值請輸入：/set <key> <value>")
    rows.append([button("← 回參數分類", "m:params")])
    return {"type": "menu", "text": "\n".join(lines), "buttons": with_home(rows)}


def handle_params_callback(
    data: str,
    *,
    load_fn: Callable[[], dict] = store_load,
    update_fn: Callable[[Callable[[dict], None]], dict] = store_update,
) -> dict | None:
    if data == "m:params":
        return params_categories_menu(load_fn())
    if data.startswith("cfg:cat:"):
        category = data.split(":", 2)[2]
        return params_category_menu(load_fn(), category)
    if data.startswith("cfg:toggle:"):
        key = data.split(":", 2)[2]
        spec = SPECS_BY_KEY.get(key)
        if spec is None or spec.kind != "bool":
            return params_categories_menu(load_fn())

        def mutate(cfg: dict) -> None:
            current = bool(get_param(cfg, key))
            set_param_in_config(cfg, key, not current)

        updated = update_fn(mutate)
        return params_category_menu(updated, spec.category)
    return None


def handle_config_command(
    text: str,
    *,
    load_fn: Callable[[], dict] = store_load,
    update_fn: Callable[[Callable[[dict], None]], dict] = store_update,
) -> dict | None:
    """Handle Telegram text commands: /config, /settings, /get, /set, /reset."""
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(maxsplit=2)
    cmd = parts[0].split("@", 1)[0].lower()

    if cmd in {"/config", "/settings"}:
        cfg = load_fn()
        if len(parts) >= 2 and parts[1].strip() in CATEGORY_LABELS:
            return params_category_menu(cfg, parts[1].strip())
        return params_categories_menu(cfg)

    if cmd == "/get":
        if len(parts) < 2:
            return {"type": "menu", "text": "用法：/get <key>（例如 /get dead_farm.inactive_days）", "buttons": with_home([])}
        key = parts[1].strip()
        spec = SPECS_BY_KEY.get(key)
        if spec is None:
            return {"type": "menu", "text": f"找不到參數：{key}\n請輸入 /config 查看可用參數。", "buttons": with_home([])}
        val = get_param(load_fn(), key)
        bounds = ""
        if spec.min_value is not None or spec.max_value is not None:
            bounds = f"\n範圍：{spec.min_value} ~ {spec.max_value}"
        return {
            "type": "menu",
            "text": f"{spec.key} = {format_value(spec, val)}\n說明：{spec.label}\n預設：{format_value(spec, spec.default)}{bounds}",
            "buttons": with_home([[button(f"查看 {CATEGORY_LABELS[spec.category]}", f"cfg:cat:{spec.category}")]]),
        }

    if cmd == "/set":
        if len(parts) < 3:
            return {"type": "menu", "text": "用法：/set <key> <value>（例如 /set dead_farm.inactive_days 3）", "buttons": with_home([])}
        key = parts[1].strip()
        raw_val = parts[2].strip()
        spec = SPECS_BY_KEY.get(key)
        if spec is None:
            return {"type": "menu", "text": f"不允許或未知的參數：{key}\n請輸入 /config 查看可用參數。", "buttons": with_home([])}
        result_box: dict[str, Any] = {}
        try:
            def mutate(cfg: dict) -> None:
                old_v, new_v = set_param_in_config(cfg, key, raw_val)
                result_box["old"] = old_v
                result_box["new"] = new_v

            update_fn(mutate)
        except ValueError as exc:
            return {"type": "menu", "text": f"設定失敗：{exc}", "buttons": with_home([])}

        return {
            "type": "menu",
            "text": (
                f"已更新 {spec.key}（{spec.label}）\n"
                f"{format_value(spec, result_box['old'])} → {format_value(spec, result_box['new'])}"
            ),
            "buttons": with_home([[button(f"查看 {CATEGORY_LABELS[spec.category]}", f"cfg:cat:{spec.category}")]]),
        }

    if cmd == "/reset":
        if len(parts) < 2:
            return {"type": "menu", "text": "用法：/reset <key>", "buttons": with_home([])}
        key = parts[1].strip()
        spec = SPECS_BY_KEY.get(key)
        if spec is None:
            return {"type": "menu", "text": f"找不到參數：{key}", "buttons": with_home([])}
        result_box: dict[str, Any] = {}
        try:
            def mutate(cfg: dict) -> None:
                old_v, new_v = set_param_in_config(cfg, key, spec.default)
                result_box["old"] = old_v
                result_box["new"] = new_v

            update_fn(mutate)
        except ValueError as exc:
            return {"type": "menu", "text": f"重設失敗：{exc}", "buttons": with_home([])}

        return {
            "type": "menu",
            "text": (
                f"已重設 {spec.key} 為預設值：\n"
                f"{format_value(spec, result_box['old'])} → {format_value(spec, result_box['new'])}"
            ),
            "buttons": with_home([[button(f"查看 {CATEGORY_LABELS[spec.category]}", f"cfg:cat:{spec.category}")]]),
        }

    return None



def get_runtime_param(key: str, config: dict | None = None) -> Any:
    """Read a runtime parameter from config (or store.load() if omitted), falling back to default."""
    if config is None:
        try:
            config = store_load()
        except Exception:
            config = {}
    return get_param(config, key)


def runtime_farm_overrides(config: dict | None = None) -> dict[str, Any]:
    """Return runtime overrides for farm_rules and oasis_combat."""
    if config is None:
        try:
            config = store_load()
        except Exception:
            config = {}
    return {
        "send_earliest_sec": int(get_param(config, "farm.send_earliest_sec")),
        "send_latest_sec": int(get_param(config, "farm.send_latest_sec")),
        "send_hard_sec": int(get_param(config, "farm.send_hard_sec")),
        "reopen_headroom": float(get_param(config, "farm.reopen_headroom")),
        "clear_steady_margin": float(get_param(config, "farm.clear_steady_margin")),
        "stage2_max_loss_rate": float(get_param(config, "farm.stage2_max_loss_rate")),
    }
