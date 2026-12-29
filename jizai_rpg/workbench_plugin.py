"""Jizai RPG Web 工作台后端插件（``rpg_studio``）。

严格遵循 ``jizaihou/docs/WEB_UI_PLUGINS.md`` 的全部安全与生命周期契约：
- 仅注册精确静态 ``/api/rpg/*`` 路由，全部继承回环 Host/Origin 校验与 Bearer 鉴权；
- 只读查询型 POST 路由显式声明 ``read_only=True``，所有写接口须管理员 Token、
  有效 ``X-Jizai-Arm`` 布防令牌且写入 ``engine.audit_ledger`` 审计链；
- 严格校验 JSON 体（拒绝未知字段、非有限数、超大体与类型冒充）及回环 CDP 地址；
- 通过 ``register_stop_hook`` 在停机时回收全部 CDP 会话与工作区句柄；
- 支持 ``JIZAIHOU_DISABLE_PLUGINS`` / ``JIZAIHOU_DISABLED_PLUGINS`` 禁用不导入语义。
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from jizaihou.bridges.web_ui import HttpJsonError, _redact, read_json_body
from jizaihou.core.kernel import get_disabled_plugin_names, is_plugins_disabled

PLUGIN_NAME = "rpg_studio"
UI_PLUGIN_DIR = Path(__file__).resolve().parent / "ui_plugin"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_ARM_SCOPES = frozenset({"all", "vxace", "mvmz"})
_DEFAULT_ARM_TTL_SEC = 60
_MAX_ARM_TTL_SEC = 900
_MAX_MUTATE_BODY_BYTES = 262_144
_MAX_LIBRARY_ITEMS = 20
_MAX_SCAN_PORTS = 16
_DEFAULT_SCAN_PORTS: tuple[int, ...] = (9222, 9223, 9229, 19222, 19223, 19229)
_MAX_SYSTEM_JSON_BYTES = 8 * 1024 * 1024
_MAX_PACKAGE_JSON_BYTES = 1 * 1024 * 1024
_PROBE_PORT_TIMEOUT_SEC = 0.25
_PROBE_MAX_WORKERS = 8
_BLOCKED_CDP_URL_PREFIXES: tuple[str, ...] = ("devtools://", "chrome://", "edge://")
_LIBRARY_ALLOWED_ENGINES = frozenset({"vxace", "mv", "mz", "unknown"})
_MZ_EXCLUDED_SAVES = frozenset({"config.rmmzsave", "global.rmmzsave"})
_MV_EXCLUDED_SAVES = frozenset({"config.rpgsave", "global.rpgsave"})

_VXACE_DB_KINDS = frozenset(
    {"actors", "classes", "items", "weapons", "armors", "skills", "maps", "sounds"}
)
_MVMZ_INSPECT_SECTIONS = frozenset(
    {"overview", "maps", "inventory", "actors", "switches", "variables", "catalog"}
)
_MVMZ_CATALOG_KINDS = frozenset({"items", "weapons", "armors"})
_SOUND_UPDATE_KEYS = frozenset({"index", "name", "mute", "volume", "pitch"})
_AUTO_BACKUP_POLICY_KEYS = frozenset(
    {
        "enabled",
        "interval_sec",
        "max_snapshots",
        "max_total_mb",
        "include_autosave",
        "include_system_save",
    }
)
_AUTO_BACKUP_SCHEMA_VERSION = 1

_DIGITS_RE = re.compile(r"^[0-9]+$")
_GOAL_COORD_RE = re.compile(r"^[0-9]{1,9},[0-9]{1,9}$")


def _is_plugin_disabled(workbench: Any | None = None) -> bool:
    """检查当前环境或工作台是否禁用了 ``rpg_studio`` 插件。"""
    if is_plugins_disabled():
        return True
    if PLUGIN_NAME in get_disabled_plugin_names():
        return True
    if workbench is not None:
        if getattr(workbench, "plugins_disabled", False):
            return True
        disabled = getattr(workbench, "_disabled", None)
        if disabled is not None and PLUGIN_NAME in disabled:
            return True
    return False


def _require_text(
    value: Any,
    error_code: str,
    *,
    allow_empty: bool = False,
    max_len: int = 2048,
    forbid_ctrl: bool = True,
) -> str:
    if not isinstance(value, str) or len(value) > max_len or "\x00" in value:
        raise HttpJsonError(400, error_code)
    if forbid_ctrl and any(ord(ch) < 32 for ch in value):
        raise HttpJsonError(400, error_code)
    if not allow_empty and not value.strip():
        raise HttpJsonError(400, error_code)
    return value


def _require_bool(value: Any, error_code: str) -> bool:
    if type(value) is not bool:
        raise HttpJsonError(400, error_code)
    return value


def _require_int(value: Any, error_code: str, *, low: int, high: int) -> int:
    if type(value) is not int or not (low <= value <= high):
        raise HttpJsonError(400, error_code)
    return value


def _require_number(value: Any, error_code: str, *, low: float, high: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not (low <= value <= high):
        raise HttpJsonError(400, error_code)
    return float(value)


def _single_query_value(query: dict[str, list[str]], key: str, error_code: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    if len(values) > 1:
        raise HttpJsonError(400, error_code)
    return values[0]


def _parse_bool_query(
    query: dict[str, list[str]],
    key: str,
    *,
    default: bool = False,
) -> bool:
    raw = _single_query_value(query, key, f"invalid_{key}")
    if raw is None or raw == "":
        return default
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    raise HttpJsonError(400, f"invalid_{key}")


def _parse_int_query(
    query: dict[str, list[str]],
    key: str,
    *,
    default: int,
    low: int,
    high: int,
) -> int:
    raw = _single_query_value(query, key, f"invalid_{key}")
    if raw is None or raw == "":
        return default
    raw = raw.strip()
    if len(raw) > 12 or not _DIGITS_RE.fullmatch(raw):
        raise HttpJsonError(400, f"invalid_{key}")
    val = int(raw)
    if not (low <= val <= high):
        raise HttpJsonError(400, f"invalid_{key}")
    return val


def _parse_required_int_query(
    query: dict[str, list[str]],
    key: str,
    *,
    error_code: str,
    low: int,
    high: int,
) -> int:
    raw = _single_query_value(query, key, error_code)
    if raw is None or raw.strip() == "":
        raise HttpJsonError(400, error_code)
    cleaned = raw.strip()
    if len(cleaned) > 12 or not _DIGITS_RE.fullmatch(cleaned):
        raise HttpJsonError(400, error_code)
    val = int(cleaned)
    if not (low <= val <= high):
        raise HttpJsonError(400, error_code)
    return val


def _parse_optional_int_query(
    query: dict[str, list[str]],
    key: str,
    *,
    error_code: str,
    low: int,
    high: int,
) -> int | None:
    raw = _single_query_value(query, key, error_code)
    if raw is None or raw == "":
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 12 or not _DIGITS_RE.fullmatch(cleaned):
        raise HttpJsonError(400, error_code)
    val = int(cleaned)
    if not (low <= val <= high):
        raise HttpJsonError(400, error_code)
    return val


def _validate_loopback_ws_url(value: Any) -> str:
    """严格校验回环 ``ws://`` CDP 地址，禁止非回环主机与凭据/空白注入。"""
    raw = _require_text(value, "invalid_ws_url", max_len=2048)
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise HttpJsonError(400, "invalid_ws_url")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise HttpJsonError(400, "invalid_ws_url") from None

    if parsed.scheme.lower() != "ws":
        raise HttpJsonError(400, "invalid_ws_scheme")
    if parsed.hostname not in _LOOPBACK_HOSTS:
        raise HttpJsonError(403, "non_loopback_ws")
    if parsed.username is not None or parsed.password is not None:
        raise HttpJsonError(400, "invalid_ws_url")
    if port is None or not (1 <= port <= 65535):
        raise HttpJsonError(400, "invalid_ws_url")
    if parsed.query or parsed.fragment:
        raise HttpJsonError(400, "invalid_ws_url")
    return raw


def _append_audit(engine: Any, event_type: str, payload: dict[str, Any]) -> None:
    ledger = getattr(engine, "audit_ledger", None)
    if ledger is not None:
        ledger.append(event_type, _redact(payload))


def _close_session(resource: Any) -> bool:
    closer = getattr(resource, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:
            logging.getLogger(__name__).exception("Failed to close RPG CDP session")
            return False
    return True


def _compute_rel_posix(path_str: Any, base_dir: Path) -> str | None:
    if not isinstance(path_str, str) or not path_str:
        return None
    try:
        return Path(path_str).resolve().relative_to(base_dir.resolve()).as_posix()
    except (OSError, ValueError):
        return None


def _norm_dir_key(raw_path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(raw_path)))


def _is_unc_or_device_path(text: str) -> bool:
    """拦截 Windows UNC 网络共享路径与设备命名空间前缀，杜绝 SMB 445 外连与 NTLM 泄漏。"""
    if len(text) >= 2 and text[0] in ("\\", "/") and text[1] in ("\\", "/"):
        return True
    norm = text.replace("/", "\\").lower()
    return (
        norm.startswith("\\\\")
        or norm.startswith("\\\\?\\unc\\")
        or norm.startswith("\\\\.\\")
    )


def _strip_user_path_quotes(raw_dir: Any, error_code: str = "invalid_game_dir") -> str:
    """校验并剥除用户输入路径首尾空白及成对首尾引号（``"`` 或 ``'``）。"""
    text = _require_text(raw_dir, error_code, max_len=2048).strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        raise HttpJsonError(400, error_code)
    return text


def _has_rgss3a_archive(target_dir: Path) -> bool:
    """检测目录单层是否存在 VX Ace 加密资源包（如 ``Game.rgss3a``）。"""
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return False
    for entry in entries:
        if entry.is_symlink():
            continue
        if not entry.name.lower().endswith(".rgss3a"):
            continue
        try:
            if entry.is_file():
                return True
        except OSError:
            continue
    return False


def _has_game_root_marker(target_dir: Path) -> bool:
    """判断目录是否包含 VX Ace / MZ / MV 或 ``.rgss3a`` 加密包的根目录标志。"""
    try:
        if not target_dir.is_dir():
            return False
        if (target_dir / "Data").is_dir() and (target_dir / "Data" / "System.rvdata2").is_file():
            return True
        if (target_dir / "data" / "System.json").is_file() and (
            (target_dir / "js" / "rmmz_core.js").is_file()
            or (target_dir / "js" / "rmmz_managers.js").is_file()
            or (target_dir / "js" / "rpg_core.js").is_file()
        ):
            return True
        if (target_dir / "www" / "data" / "System.json").is_file():
            return True
        if _has_rgss3a_archive(target_dir):
            return True
    except OSError:
        return False
    return False


def _resolve_file_to_game_dir(file_path: Path) -> Path:
    """将游戏目录内普通文件（如 ``Game.exe``、``Save01.rvdata2``）回退定位到游戏根目录。"""
    parent = file_path.parent
    parent_low = parent.name.lower()
    if parent_low in ("save", "data", "www"):
        grandparent = parent.parent
        if parent_low in ("save", "data") and grandparent.name.lower() == "www":
            great_grand = grandparent.parent
            if great_grand != grandparent and _has_game_root_marker(great_grand):
                return great_grand
        if grandparent != parent and _has_game_root_marker(grandparent):
            return grandparent
    return parent


def _resolve_dir_to_game_dir(dir_path: Path) -> Path:
    """若用户直接传入游戏子目录（如 ``www/``、``Data/``、``Save/``、``www/save/``），自动回退至游戏根目录。"""
    name_low = dir_path.name.lower()
    if name_low in ("www", "data", "save"):
        parent = dir_path.parent
        if name_low in ("data", "save") and parent.name.lower() == "www":
            grandparent = parent.parent
            if grandparent != parent and _has_game_root_marker(grandparent):
                return grandparent
        if parent != dir_path and _has_game_root_marker(parent):
            return parent
    return dir_path


def _normalize_user_game_dir(raw_dir: str) -> Path:
    """清洗用户粘贴的游戏目录路径，严格拦截 UNC/设备路径，支持引号剥除与文件/子目录回退定位。"""
    cleaned = _strip_user_path_quotes(raw_dir, "invalid_game_dir")
    if _is_unc_or_device_path(cleaned):
        raise HttpJsonError(400, "invalid_game_dir")
    try:
        expanded = Path(cleaned).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise HttpJsonError(400, "invalid_game_dir")
        candidate = expanded.resolve()
        is_file = candidate.is_file()
        is_dir = candidate.is_dir() if not is_file else False
    except HttpJsonError:
        raise
    except (OSError, ValueError):
        raise HttpJsonError(400, "invalid_game_dir") from None

    if is_file:
        target_dir = _resolve_file_to_game_dir(candidate)
    elif is_dir:
        target_dir = _resolve_dir_to_game_dir(candidate)
    else:
        raise HttpJsonError(404, "game_dir_not_found")

    try:
        if not target_dir.is_dir():
            raise HttpJsonError(404, "game_dir_not_found")
    except OSError:
        raise HttpJsonError(400, "invalid_game_dir") from None
    return target_dir


def _resolve_engine_home(engine: Any) -> Path | None:
    home = getattr(engine, "home", None)
    if home is None:
        kernel = getattr(engine, "kernel", None)
        home = getattr(kernel, "home", None)
    if home is None:
        return None
    try:
        return Path(home)
    except (TypeError, ValueError):
        return None


def _resolve_library_path(engine: Any) -> Path | None:
    home = _resolve_engine_home(engine)
    if home is None:
        return None
    return home / "rpg_library.json"


def _resolve_auto_backup_config_path(engine: Any) -> Path | None:
    home = _resolve_engine_home(engine)
    if home is None:
        return None
    return home / "rpg_auto_backup.json"


def _is_link_or_junction_path(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return True
    return False


def _resolve_auto_backup_game_dir(raw_dir: Any) -> Path:
    """严格解析自动备份目标游戏目录（去引号、禁 UNC/设备路径、禁 symlink/junction，支持文件/子目录回退）。"""
    cleaned = _strip_user_path_quotes(raw_dir, "invalid_game_dir")
    if _is_unc_or_device_path(cleaned):
        raise HttpJsonError(400, "invalid_game_dir")
    try:
        expanded = Path(cleaned).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise HttpJsonError(400, "invalid_game_dir")
        if not os.path.lexists(expanded):
            raise HttpJsonError(404, "game_dir_not_found")
        if _is_link_or_junction_path(expanded):
            raise HttpJsonError(400, "symlink_not_allowed")
        candidate = expanded.resolve(strict=True)
        if _is_unc_or_device_path(str(candidate)):
            raise HttpJsonError(400, "invalid_game_dir")
        is_file = candidate.is_file()
        is_dir = candidate.is_dir() if not is_file else False
    except HttpJsonError:
        raise
    except (OSError, ValueError):
        raise HttpJsonError(400, "invalid_game_dir") from None

    if is_file:
        target_dir = _resolve_file_to_game_dir(candidate)
    elif is_dir:
        target_dir = _resolve_dir_to_game_dir(candidate)
    else:
        raise HttpJsonError(404, "game_dir_not_found")

    try:
        if _is_link_or_junction_path(target_dir):
            raise HttpJsonError(400, "symlink_not_allowed")
        resolved = target_dir.resolve(strict=True)
        if _is_unc_or_device_path(str(resolved)) or not resolved.is_dir():
            raise HttpJsonError(400, "invalid_game_dir")
    except HttpJsonError:
        raise
    except OSError:
        raise HttpJsonError(400, "invalid_game_dir") from None
    return resolved


def _sanitize_auto_backup_policy_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if raw.keys() - _AUTO_BACKUP_POLICY_KEYS:
        return None
    enabled = raw.get("enabled", False)
    interval_sec = raw.get("interval_sec", 5.0)
    max_snapshots = raw.get("max_snapshots", 20)
    max_total_mb = raw.get("max_total_mb", 128)
    include_autosave = raw.get("include_autosave", True)
    include_system_save = raw.get("include_system_save", False)
    if type(enabled) is not bool:
        return None
    if type(interval_sec) not in (int, float) or not math.isfinite(interval_sec):
        return None
    if not (1.0 <= float(interval_sec) <= 300.0):
        return None
    if type(max_snapshots) is not int or not (1 <= max_snapshots <= 200):
        return None
    if type(max_total_mb) is not int or not (8 <= max_total_mb <= 2048):
        return None
    if type(include_autosave) is not bool:
        return None
    if type(include_system_save) is not bool:
        return None
    return {
        "enabled": enabled,
        "interval_sec": float(interval_sec),
        "max_snapshots": max_snapshots,
        "max_total_mb": max_total_mb,
        "include_autosave": include_autosave,
        "include_system_save": include_system_save,
    }


def _load_auto_backup_config_file(
    config_path: Path | None, *, initial: bool = True
) -> dict[str, dict[str, Any]] | None:
    """加载 `<home>/rpg_auto_backup.json`；返回 None 表示原配置不可读/损坏，禁止覆盖。"""
    if config_path is None:
        return {}
    try:
        info = config_path.lstat()
    except FileNotFoundError:
        return {} if initial else None
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    raw_games = data.get("games")
    if not isinstance(raw_games, dict):
        return None
    cleaned: dict[str, dict[str, Any]] = {}
    for _, entry in raw_games.items():
        if not isinstance(entry, dict):
            return None
        gdir = entry.get("game_dir")
        if (
            not isinstance(gdir, str)
            or not gdir.strip()
            or "\x00" in gdir
            or _is_unc_or_device_path(gdir.strip())
        ):
            return None
        policy = _sanitize_auto_backup_policy_dict(entry.get("policy"))
        if policy is None:
            return None
        broot = entry.get("backup_root")
        if broot is not None and (
            not isinstance(broot, str)
            or not broot.strip()
            or "\x00" in broot
            or _is_unc_or_device_path(broot.strip())
        ):
            return None
        updated_at = entry.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = ""
        key = _norm_dir_key(gdir)
        cleaned[key] = {
            "game_dir": gdir,
            "backup_root": broot,
            "policy": policy,
            "updated_at": updated_at,
        }
    return cleaned


def _save_auto_backup_config_file(
    config_path: Path | None, entries: dict[str, dict[str, Any]]
) -> bool:
    if config_path is None:
        return False
    config_path.parent.mkdir(parents=True, exist_ok=True)
    games_payload = {
        rec["game_dir"]: {
            "game_dir": rec["game_dir"],
            "backup_root": rec.get("backup_root"),
            "policy": rec["policy"],
            "updated_at": rec.get("updated_at") or "",
        }
        for rec in entries.values()
    }
    payload = json.dumps(
        {
            "schema_version": _AUTO_BACKUP_SCHEMA_VERSION,
            "games": games_payload,
        },
        ensure_ascii=False,
        indent=2,
    )
    tmp_path = config_path.with_name(
        f".{config_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, config_path)
    except Exception:
        if os.path.lexists(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return True


def _stop_watcher(watcher: Any) -> bool:
    stopper = getattr(watcher, "stop", None)
    if callable(stopper):
        try:
            stopper()
        except Exception:
            logging.getLogger(__name__).exception("Failed to stop RPG auto-backup watcher")
            return False
    return True


def _sanitize_library_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    game_dir = raw.get("game_dir")
    if (
        not isinstance(game_dir, str)
        or not game_dir.strip()
        or "\x00" in game_dir
        or _is_unc_or_device_path(game_dir.strip())
    ):
        return None
    engine_kind = raw.get("engine")
    if not isinstance(engine_kind, str) or engine_kind not in _LIBRARY_ALLOWED_ENGINES:
        engine_kind = "unknown"
    title = raw.get("title")
    if not isinstance(title, str):
        title = ""
    exe_name = raw.get("exe_name")
    if not isinstance(exe_name, str) or not exe_name.strip():
        exe_name = None
    last_port = raw.get("last_port")
    if type(last_port) is not int or not (1 <= last_port <= 65535):
        last_port = None
    last_opened = raw.get("last_opened")
    if not isinstance(last_opened, str) or not last_opened.strip():
        last_opened = ""
    return {
        "game_dir": game_dir,
        "engine": engine_kind,
        "title": title,
        "exe_name": exe_name,
        "last_port": last_port,
        "last_opened": last_opened,
    }


def _load_library_file(
    library_path: Path | None, *, initial: bool = True
) -> list[dict[str, Any]] | None:
    """空列表表示新库或内存库，None 表示原库不可读，禁止覆盖。"""
    if library_path is None:
        return []
    try:
        info = library_path.lstat()
    except FileNotFoundError:
        return [] if initial else None
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        data = json.loads(library_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None

    raw_items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(raw_items, list):
        return None

    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_items:
        clean = _sanitize_library_record(entry)
        if clean is None:
            return None
        key = _norm_dir_key(clean["game_dir"])
        if key in seen:
            continue
        seen.add(key)
        items.append(clean)

    items.sort(key=lambda it: str(it.get("last_opened") or ""), reverse=True)
    return items[:_MAX_LIBRARY_ITEMS]


def _save_library_file(library_path: Path | None, items: list[dict[str, Any]]) -> None:
    if library_path is None:
        return
    library_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"items": items[:_MAX_LIBRARY_ITEMS]}, ensure_ascii=False, indent=2)
    tmp_path = library_path.with_name(f".{library_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, library_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _scan_exe_candidates(target_dir: Path) -> tuple[str | None, list[str]]:
    """扫描目录单层 `.exe` 候选（`Game.exe` 优先，过滤卸载/崩溃/通知辅助程序）。"""
    candidates: list[str] = []
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        return None, []
    for entry in entries:
        if entry.is_symlink():
            continue
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        name = entry.name
        low = name.lower()
        if not low.endswith(".exe") or len(name) <= 4:
            continue
        if low.startswith("unins") or "notification_helper" in low or "crash" in low:
            continue
        candidates.append(name)

    candidates.sort(key=lambda n: (0 if n.lower() == "game.exe" else 1, n.lower(), n))
    return (candidates[0] if candidates else None), candidates


def _validate_single_exe_name(name: Any) -> str:
    raw = _require_text(name, "invalid_exe_name", max_len=256)
    if raw.strip() != raw:
        raise HttpJsonError(400, "invalid_exe_name")
    if "/" in raw or "\\" in raw or ":" in raw:
        raise HttpJsonError(400, "invalid_exe_name")
    if ".." in raw or raw.startswith("."):
        raise HttpJsonError(400, "invalid_exe_name")
    if not raw.lower().endswith(".exe") or len(raw) <= 4:
        raise HttpJsonError(400, "invalid_exe_name")
    if Path(raw).name != raw:
        raise HttpJsonError(400, "invalid_exe_name")
    return raw


def _read_mvmz_system_title(sys_json_path: Path) -> str:
    try:
        if sys_json_path.is_symlink() or not sys_json_path.is_file():
            return ""
        if sys_json_path.stat().st_size > _MAX_SYSTEM_JSON_BYTES:
            return ""
        data = json.loads(sys_json_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return ""
    if isinstance(data, dict) and isinstance(data.get("gameTitle"), str):
        return data["gameTitle"]
    return ""


def _scan_mvmz_saves(save_dir: Path, suffix: str, excluded: frozenset[str]) -> list[dict[str, Any]]:
    if save_dir.is_symlink() or not save_dir.is_dir():
        return []
    saves: list[dict[str, Any]] = []
    try:
        entries = sorted(save_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for entry in entries:
        if entry.is_symlink():
            continue
        low = entry.name.lower()
        if not low.endswith(suffix) or low in excluded:
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.lstat()
        except OSError:
            continue
        saves.append({"name": entry.name, "size": st.st_size, "mtime": st.st_mtime})
    return saves


def _detect_mvmz_launch_warnings(target_dir: Path) -> list[str]:
    """诊断 MV/MZ 目录中可能阻断调试启动的配置（NW.js ``--disable-devtools`` 与 Steam DRM）。"""
    warnings: list[str] = []

    has_disable_devtools = False
    for pkg_path in (target_dir / "package.json", target_dir / "www" / "package.json"):
        try:
            if pkg_path.is_symlink() or not pkg_path.is_file():
                continue
            if pkg_path.stat().st_size > _MAX_PACKAGE_JSON_BYTES:
                continue
            pkg_data = json.loads(pkg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if not isinstance(pkg_data, dict):
            continue
        raw_args = pkg_data.get("chromium-args")
        tokens: list[str] = []
        if isinstance(raw_args, str):
            tokens = raw_args.split()
        elif isinstance(raw_args, list):
            for entry in raw_args:
                if isinstance(entry, str):
                    tokens.extend(entry.split())
        if any(
            tok.lower() == "--disable-devtools" or tok.lower().startswith("--disable-devtools=")
            for tok in tokens
        ):
            has_disable_devtools = True
            break
    if has_disable_devtools:
        warnings.append("disable_devtools_flag")

    has_steam_api = False
    try:
        entries = list(target_dir.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_symlink():
            continue
        low = entry.name.lower()
        if not (low.startswith("steam_api") and low.endswith(".dll")):
            continue
        try:
            if entry.is_file():
                has_steam_api = True
                break
        except OSError:
            continue
    if has_steam_api:
        warnings.append("steam_drm_detected")

    return warnings


def _is_filtered_cdp_target(item_type: str, item_url: str, item_title: str) -> bool:
    """过滤 DevTools 面板、浏览器内置页面与扩展后台页，避免误连或噪音目标。"""
    t_low = item_type.lower()
    u_low = item_url.lower().strip()
    title_low = item_title.lower()
    if any(u_low.startswith(prefix) for prefix in _BLOCKED_CDP_URL_PREFIXES):
        return True
    if (
        t_low == "background_page"
        or "_generated_background_page.html" in u_low
        or "cryptotokenextension" in title_low
    ):
        return True
    return False


def _probe_loopback_port(port: int, timeout: float = _PROBE_PORT_TIMEOUT_SEC) -> bool:
    """对 127.0.0.1 指定回环端口做短超时 TCP 探活，快速过滤未监听端口。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False


def _probe_open_loopback_ports(
    ports: list[int],
    timeout: float = _PROBE_PORT_TIMEOUT_SEC,
) -> list[int]:
    """使用受限线程池并发探活候选回环端口，按原顺序返回处于监听态的端口列表。"""
    if not ports:
        return []
    workers = min(len(ports), _PROBE_MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda p: _probe_loopback_port(p, timeout), ports))
    return [port for port, is_open in zip(ports, results) if is_open]


def _spawn_detached_process(args: list[str], cwd: Path) -> int | None:
    """以完全解耦方式启动外部游戏进程，不继承标准流并消除 Python GC ``ResourceWarning``。"""
    popen_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
        if creationflags:
            popen_kwargs["creationflags"] = creationflags
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(args, **popen_kwargs)
    pid = getattr(proc, "pid", None)
    if os.name == "nt":
        # Windows 进程为引用计数内核对象：关闭父进程句柄立即释放资源且绝不终止子进程，
        # 同时标记 _child_created=False 避免 Popen.__del__ 发出 ResourceWarning。
        handle = getattr(proc, "_handle", None)
        if handle is not None and hasattr(handle, "Close"):
            try:
                handle.Close()
            except OSError:
                pass
        if hasattr(proc, "_child_created"):
            proc._child_created = False
    else:
        def _reap(child: subprocess.Popen[Any]) -> None:
            try:
                child.wait()
            except Exception:
                pass

        reaper = threading.Thread(target=_reap, args=(proc,), name="jizai-rpg-reap", daemon=True)
        reaper.start()
    return pid


def _find_free_loopback_port(start: int = 19222, end: int = 19299) -> int:
    for port in range(start, end + 1):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise HttpJsonError(503, "no_free_debug_port")


def register_rpg_plugin(
    workbench: Any,
    *,
    cdp_eval_factory: Callable[[str], Any] | None = None,
    process_launcher: Callable[[list[str], Path], Any] | None = None,
    vxace_live_probe_factory: Callable[..., Any] | None = None,
    vxace_process_finder: Callable[[], list[dict[str, Any]]] | None = None,
    vxace_doctor_runner: Callable[..., dict[str, Any]] | None = None,
) -> bool:
    """向 ``JizaiWebWorkbench`` 注册 ``rpg_studio`` 全套 ``/api/rpg/*`` 路由与停机钩子。

    若环境或工作台已禁用可选插件（或单独禁用了 ``rpg_studio``），直接早退且不导入
    任何 RPG 业务子模块。
    """
    if _is_plugin_disabled(workbench):
        return False

    # 延迟导入业务子模块，确保禁用插件时不会产生多余导入
    from . import __version__ as plugin_version
    from .marshal48 import MarshalError
    from .mvmz import MvMzCdpAdapter, MvMzError, build_mvmz_jct_bundle
    from .vxace import VxAceError, VxAceWorkspace

    engine = workbench.engine
    lock = threading.RLock()
    library_path = _resolve_library_path(engine)
    library_items = _load_library_file(library_path)
    auto_backup_config_path = _resolve_auto_backup_config_path(engine)
    auto_backup_entries = _load_auto_backup_config_file(auto_backup_config_path)
    auto_backup_mem_base: Path | None = None
    backup_watcher: Any | None = None

    def library_ready_locked() -> bool:
        nonlocal library_items
        if library_items is None:
            library_items = _load_library_file(library_path, initial=False)
        return library_items is not None

    def auto_backup_ready_locked() -> bool:
        nonlocal auto_backup_entries
        if auto_backup_entries is None:
            auto_backup_entries = _load_auto_backup_config_file(
                auto_backup_config_path, initial=False
            )
        return auto_backup_entries is not None

    def compute_backup_root_locked(resolved_game_dir: Path) -> Path:
        nonlocal auto_backup_mem_base
        game_hash = hashlib.sha256(
            _norm_dir_key(resolved_game_dir).encode("utf-8")
        ).hexdigest()[:16]
        home = _resolve_engine_home(engine)
        if home is not None:
            return (home / "rpg_auto_backups" / game_hash).resolve(strict=False)
        if auto_backup_mem_base is None:
            auto_backup_mem_base = (
                Path(tempfile.gettempdir())
                / f"jizai_rpg_mem_backups_{os.getpid()}_{id(lock)}"
            )
        return (auto_backup_mem_base / game_hash).resolve(strict=False)

    def get_backup_watcher_locked() -> Any:
        nonlocal backup_watcher
        if backup_watcher is None:
            from .save_backup import SaveBackupWatcher

            backup_watcher = SaveBackupWatcher()
        return backup_watcher

    def raise_for_save_backup_error(exc: Exception) -> None:
        code = getattr(exc, "code", None)
        if not isinstance(code, str) or not code:
            code = "save_backup_error"
        if code in ("game_dir_not_found", "snapshot_not_found"):
            raise HttpJsonError(404, code) from None
        if code == "watcher_stopped":
            raise HttpJsonError(503, "rpg_studio_stopped") from None
        if code in ("unsafe_path", "invalid_path"):
            raise HttpJsonError(400, "invalid_game_dir") from None
        raise HttpJsonError(400, code) from None

    # 若持久化配置中已有 enabled=True 的游戏，按需恢复后台守护（默认无配置时不导入 save_backup）
    if auto_backup_entries:
        enabled_boot_entries = [
            rec for rec in auto_backup_entries.values() if rec["policy"].get("enabled") is True
        ]
        if enabled_boot_entries:
            from .save_backup import SaveBackupError

            boot_watcher = get_backup_watcher_locked()
            for rec in enabled_boot_entries:
                try:
                    resolved_dir = _resolve_auto_backup_game_dir(rec["game_dir"])
                    broot = compute_backup_root_locked(resolved_dir)
                    boot_watcher.configure_game(resolved_dir, broot, rec["policy"])
                except (HttpJsonError, SaveBackupError, OSError):
                    logging.getLogger(__name__).warning(
                        "Skipped restoring RPG auto-backup watcher entry for %s",
                        rec.get("game_dir"),
                    )

    closed = False
    arm: dict[str, Any] | None = None

    vxace_ws: VxAceWorkspace | None = None
    vxace_db_cache: dict[str, Any] | None = None

    mvmz_session: Any | None = None
    mvmz_adapter: MvMzCdpAdapter | None = None
    mvmz_ws_url: str | None = None
    mvmz_detect: dict[str, Any] | None = None

    def require_open() -> None:
        if closed:
            raise HttpJsonError(503, "rpg_studio_stopped")

    def require_admin(request: Any) -> None:
        if getattr(request, "token_role", None) != "admin":
            raise HttpJsonError(403, "readonly_token")

    def arm_status_locked() -> tuple[bool, str | None, int]:
        nonlocal arm
        if arm is None:
            return False, None, 0
        remaining = arm["expires"] - time.monotonic()
        if remaining <= 0:
            arm = None
            return False, None, 0
        return True, arm["scope"], max(1, int(math.ceil(remaining)))

    def require_arm_token_valid_locked(request: Any) -> str:
        nonlocal arm
        headers = request.headers.get_all("X-Jizai-Arm", [])
        token = headers[0] if len(headers) == 1 else ""
        if arm is None or not token or not hmac.compare_digest(token.encode("utf-8"), arm["token"].encode("utf-8")):
            raise HttpJsonError(403, "not_armed")
        if time.monotonic() >= arm["expires"]:
            arm = None
            raise HttpJsonError(403, "arm_expired")
        return str(arm["scope"])

    def require_armed_locked(request: Any, required_scope: str) -> None:
        scope = require_arm_token_valid_locked(request)
        if scope not in ("all", required_scope):
            raise HttpJsonError(403, "arm_scope_mismatch")

    def require_vxace_locked(body: dict[str, Any] | None = None) -> VxAceWorkspace:
        if vxace_ws is None:
            raise HttpJsonError(400, "vxace_not_loaded")
        if body is not None and "expected_game_dir" in body:
            expected_raw = _strip_user_path_quotes(body["expected_game_dir"], "invalid_game_dir")
            if _is_unc_or_device_path(expected_raw):
                raise HttpJsonError(400, "invalid_game_dir")
            try:
                expected_resolved: str | Path = Path(expected_raw).expanduser().resolve()
            except (OSError, ValueError):
                expected_resolved = expected_raw
            if _norm_dir_key(expected_resolved) != _norm_dir_key(vxace_ws.game_dir):
                raise HttpJsonError(409, "workspace_mismatch")
        return vxace_ws

    def require_mvmz_locked() -> MvMzCdpAdapter:
        if mvmz_adapter is None:
            raise HttpJsonError(400, "mvmz_not_connected")
        return mvmz_adapter

    def get_vxace_db_locked(ws: VxAceWorkspace, *, force_reload: bool = False) -> dict[str, Any]:
        nonlocal vxace_db_cache
        if vxace_db_cache is None or force_reload:
            vxace_db_cache = ws.load_database()
        return vxace_db_cache

    def build_database_stats(db: dict[str, Any]) -> dict[str, int]:
        return {
            "actors": len(db.get("actors", {})),
            "classes": len(db.get("classes", {})),
            "items": len(db.get("items", {})),
            "weapons": len(db.get("weapons", {})),
            "armors": len(db.get("armors", {})),
            "skills": len(db.get("skills", {})),
            "maps": len(db.get("maps", {})),
            "switches": len(db.get("switches", {})),
            "variables": len(db.get("variables", {})),
            "sounds": len(db.get("sounds", [])),
        }

    def find_library_entry_locked(game_dir: str | Path) -> dict[str, Any] | None:
        key = _norm_dir_key(game_dir)
        for item in library_items or []:
            if _norm_dir_key(item["game_dir"]) == key:
                return item
        return None

    def upsert_library_locked(
        *,
        game_dir: str | Path,
        engine_kind: str,
        title: str | None = None,
        exe_name: str | None = None,
        last_port: int | None = None,
    ) -> dict[str, Any]:
        nonlocal library_items
        if not library_ready_locked():
            return {"last_port": last_port, "persisted": False, "library_load_failed": True}
        norm_dir = str(game_dir)
        key = _norm_dir_key(norm_dir)
        existing = find_library_entry_locked(norm_dir)
        merged_engine = (
            engine_kind
            if engine_kind in _LIBRARY_ALLOWED_ENGINES and engine_kind != "unknown"
            else (existing["engine"] if existing is not None else "unknown")
        )
        merged_title = (
            title
            if isinstance(title, str) and title
            else (existing["title"] if existing is not None else "")
        )
        merged_exe = (
            exe_name
            if isinstance(exe_name, str) and exe_name
            else (existing["exe_name"] if existing is not None else None)
        )
        merged_port = (
            last_port
            if type(last_port) is int and 1 <= last_port <= 65535
            else (existing["last_port"] if existing is not None else None)
        )
        record = {
            "game_dir": norm_dir,
            "engine": merged_engine,
            "title": merged_title,
            "exe_name": merged_exe,
            "last_port": merged_port,
            "last_opened": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        }
        updated = [record] + [it for it in library_items if _norm_dir_key(it["game_dir"]) != key]
        updated.sort(key=lambda it: str(it.get("last_opened") or ""), reverse=True)
        updated = updated[:_MAX_LIBRARY_ITEMS]
        try:
            _save_library_file(library_path, updated)
        except OSError:
            return {**record, "persisted": False}
        library_items = updated
        return {**record, "persisted": library_path is not None}

    def detect_game_directory(target_dir: Path) -> dict[str, Any]:
        """探测目标游戏目录引擎类型、标题、存档概览、启动诊断与可执行文件候选。"""
        exe_name, exe_candidates = _scan_exe_candidates(target_dir)
        engine_kind = "unknown"
        game_title = ""
        saves: list[dict[str, Any]] = []
        save_count = 0
        save_in_root = False
        has_dataex_cache = False
        dataex_size_bytes: int | None = None
        has_rgss3a = _has_rgss3a_archive(target_dir)
        launch_warnings: list[str] = []

        if (target_dir / "Data").is_dir() and (target_dir / "Data" / "System.rvdata2").is_file():
            engine_kind = "vxace"
            try:
                summary = VxAceWorkspace(target_dir).summary()
                game_title = str(summary.get("game_title") or "")
                saves = list(summary.get("saves") or [])
                save_count = int(summary.get("save_count", len(saves)))
                save_in_root = bool(summary.get("save_in_root", False))
                has_dataex_cache = bool(summary.get("has_dataex_cache", False))
                dataex_size_bytes = summary.get("dataex_size_bytes")
            except (OSError, VxAceError, MarshalError):
                pass
        elif (target_dir / "data" / "System.json").is_file() and (
            (target_dir / "js" / "rmmz_core.js").is_file()
            or (target_dir / "js" / "rmmz_managers.js").is_file()
        ):
            engine_kind = "mz"
            game_title = _read_mvmz_system_title(target_dir / "data" / "System.json")
            saves = _scan_mvmz_saves(target_dir / "save", ".rmmzsave", _MZ_EXCLUDED_SAVES)
            save_count = len(saves)
        elif (target_dir / "www" / "data" / "System.json").is_file():
            engine_kind = "mv"
            game_title = _read_mvmz_system_title(target_dir / "www" / "data" / "System.json")
            www_save = target_dir / "www" / "save"
            mv_save_dir = www_save if www_save.is_dir() else (target_dir / "save")
            saves = _scan_mvmz_saves(mv_save_dir, ".rpgsave", _MV_EXCLUDED_SAVES)
            save_count = len(saves)
        elif (target_dir / "data" / "System.json").is_file() and (target_dir / "js" / "rpg_core.js").is_file():
            engine_kind = "mv"
            game_title = _read_mvmz_system_title(target_dir / "data" / "System.json")
            saves = _scan_mvmz_saves(target_dir / "save", ".rpgsave", _MV_EXCLUDED_SAVES)
            save_count = len(saves)

        if engine_kind in ("mv", "mz"):
            launch_warnings = _detect_mvmz_launch_warnings(target_dir)

        return {
            "game_dir": str(target_dir),
            "engine": engine_kind,
            "game_title": game_title,
            "exe_name": exe_name,
            "exe_candidates": exe_candidates,
            "save_count": save_count,
            "save_in_root": save_in_root,
            "saves": saves,
            "has_dataex_cache": has_dataex_cache,
            "dataex_size_bytes": dataex_size_bytes,
            "has_rgss3a": has_rgss3a,
            "launch_warnings": launch_warnings,
        }

    def discover_loopback_ws_for_port(port: int, timeout: float) -> str:
        discover = getattr(engine, "discover_cdp_targets", None)
        if not callable(discover):
            raise HttpJsonError(503, "cdp_discovery_unavailable")
        try:
            found = discover([port], timeout=min(timeout, 2.0))
        except (OSError, RuntimeError, ValueError):
            raise HttpJsonError(503, "cdp_discovery_failed") from None
        if not isinstance(found, list):
            raise HttpJsonError(404, "cdp_target_not_found")

        candidates: list[tuple[int, str]] = []
        for item in found:
            if not isinstance(item, dict) or item.get("reason_code"):
                continue
            raw_ws = item.get("webSocketDebuggerUrl") or item.get("ws_url")
            if not isinstance(raw_ws, str):
                continue
            try:
                safe_ws = _validate_loopback_ws_url(raw_ws)
            except HttpJsonError:
                continue
            item_type = str(item.get("type") or "")
            item_url = str(item.get("url") or "")
            item_title = str(item.get("title") or "")
            if _is_filtered_cdp_target(item_type, item_url, item_title):
                continue
            t_low = item_type.lower()
            u_low = item_url.lower()
            if t_low == "page" and "index.html" in u_low:
                priority = 0
            elif t_low == "page":
                priority = 1
            else:
                priority = 2
            candidates.append((priority, safe_ws))

        if not candidates:
            raise HttpJsonError(404, "cdp_target_not_found")
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def open_mvmz_connection(target_ws_url: str, timeout: float) -> tuple[Any | None, MvMzCdpAdapter]:
        if cdp_eval_factory is not None:
            created = cdp_eval_factory(target_ws_url)
            if callable(created):
                return created if hasattr(created, "close") else None, MvMzCdpAdapter(created)
            eval_method = getattr(created, "evaluate_json", None)
            if callable(eval_method):
                return created, MvMzCdpAdapter(eval_method)
            raise HttpJsonError(503, "invalid_cdp_factory_result")

        from jizaihou.protocol.cdp_bridge import PersistentCdpSession

        session = PersistentCdpSession(target_ws_url, timeout=timeout)
        try:
            session.connect()
        except Exception:
            _close_session(session)
            raise
        return session, MvMzCdpAdapter(session.evaluate_json)

    def stop() -> None:
        nonlocal closed, arm, vxace_ws, vxace_db_cache
        nonlocal mvmz_session, mvmz_adapter, mvmz_ws_url, mvmz_detect
        nonlocal backup_watcher
        watcher_ref: Any | None = None
        with lock:
            closed = True
            arm = None
            vxace_ws = None
            vxace_db_cache = None
            mvmz_adapter = None
            mvmz_ws_url = None
            mvmz_detect = None
            if mvmz_session is not None and _close_session(mvmz_session):
                mvmz_session = None
            watcher_ref = backup_watcher
        if watcher_ref is not None and _stop_watcher(watcher_ref):
            with lock:
                if backup_watcher is watcher_ref:
                    backup_watcher = None

    # ------------------------------------------------------------------
    # 路由处理器
    # ------------------------------------------------------------------

    def handle_status(_request: Any) -> dict[str, Any]:
        with lock:
            require_open()
            armed, arm_scope, arm_expires_in = arm_status_locked()
            ws = vxace_ws
            vxace_info: dict[str, Any]
            if ws is not None:
                try:
                    summary = ws.summary()
                    vxace_info = {
                        "loaded": True,
                        "game_dir": summary["game_dir"],
                        "game_title": summary["game_title"],
                        "data_exists": summary["data_exists"],
                        "save_exists": summary["save_exists"],
                        "save_in_root": bool(summary.get("save_in_root", False)),
                        "valid": summary["valid"],
                        "has_dataex_cache": summary["has_dataex_cache"],
                        "dataex_size_bytes": summary["dataex_size_bytes"],
                        "saves": summary["saves"],
                        "save_count": summary["save_count"],
                    }
                except (OSError, VxAceError, MarshalError):
                    vxace_info = {
                        "loaded": True,
                        "game_dir": str(ws.game_dir),
                        "game_title": "",
                        "data_exists": ws.data_dir.is_dir(),
                        "save_exists": ws.save_dir.is_dir(),
                        "save_in_root": bool(ws.save_dir == ws.game_dir),
                        "valid": False,
                        "has_dataex_cache": False,
                        "dataex_size_bytes": None,
                        "saves": [],
                        "save_count": 0,
                    }
            else:
                vxace_info = {
                    "loaded": False,
                    "game_dir": None,
                    "game_title": "",
                    "data_exists": False,
                    "save_exists": False,
                    "save_in_root": False,
                    "valid": False,
                    "has_dataex_cache": False,
                    "dataex_size_bytes": None,
                    "saves": [],
                    "save_count": 0,
                }

            detect = dict(mvmz_detect) if mvmz_detect else {}
            mvmz_info = {
                "connected": mvmz_adapter is not None,
                "ws_url": mvmz_ws_url,
                "detected": bool(detect.get("detected", False)),
                "engine": detect.get("engine"),
                "rpgmaker_name": detect.get("rpgmaker_name", ""),
                "rpgmaker_version": detect.get("rpgmaker_version", ""),
                "game_title": detect.get("game_title", ""),
                "in_game": bool(detect.get("in_game", False)),
                "scene": detect.get("scene", ""),
            }

            return _redact(
                {
                    "plugin": PLUGIN_NAME,
                    "version": plugin_version,
                    "armed": armed,
                    "arm_scope": arm_scope,
                    "arm_expires_in": arm_expires_in,
                    "vxace": vxace_info,
                    "mvmz": mvmz_info,
                }
            )

    def handle_arm(request: Any) -> dict[str, Any]:
        nonlocal arm
        require_admin(request)
        body = read_json_body(request, max_bytes=4096)
        if body.keys() - {"scope", "scope_key", "ttl_sec", "disarm"}:
            raise HttpJsonError(400, "unknown_field")
        with lock:
            require_open()
            disarm_flag = body.get("disarm", False)
            if "disarm" in body:
                _require_bool(disarm_flag, "invalid_disarm")
            raw_scope = body.get("scope") if "scope" in body else body.get("scope_key", "all")
            scope = _require_text(raw_scope, "invalid_arm_scope", max_len=32).strip().lower()
            if disarm_flag or scope == "disarm":
                arm = None
                _append_audit(engine, "rpg_disarm", {"plugin": PLUGIN_NAME})
                return {"armed": False, "disarmed": True}
            if scope not in _ARM_SCOPES:
                raise HttpJsonError(400, "invalid_arm_scope")
            ttl = _require_int(
                body.get("ttl_sec", _DEFAULT_ARM_TTL_SEC),
                "invalid_ttl_sec",
                low=1,
                high=_MAX_ARM_TTL_SEC,
            )
            token = secrets.token_hex(32)
            arm = {"token": token, "scope": scope, "expires": time.monotonic() + ttl}
            _append_audit(
                engine,
                "rpg_arm",
                {"plugin": PLUGIN_NAME, "scope": scope, "ttl_sec": ttl},
            )
            return {
                "armed": True,
                "arm_token": token,
                "scope": scope,
                "expires_in": ttl,
            }

    def handle_disarm(request: Any) -> dict[str, Any]:
        nonlocal arm
        require_admin(request)
        body = read_json_body(request, max_bytes=4096)
        if body:
            raise HttpJsonError(400, "unknown_field")
        with lock:
            require_open()
            arm = None
            _append_audit(engine, "rpg_disarm", {"plugin": PLUGIN_NAME})
            return {"armed": False, "disarmed": True}

    def handle_vxace_open(request: Any) -> dict[str, Any]:
        nonlocal vxace_ws, vxace_db_cache
        is_admin = getattr(request, "token_role", None) == "admin"
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir"}:
            raise HttpJsonError(400, "unknown_field")
        target_dir = _normalize_user_game_dir(body.get("game_dir"))
        if not is_admin:
            with lock:
                require_open()
                if vxace_ws is not None and _norm_dir_key(vxace_ws.game_dir) != _norm_dir_key(target_dir):
                    raise HttpJsonError(403, "readonly_token")
        if not (target_dir / "Data").is_dir():
            raise HttpJsonError(400, "missing_data_dir")

        ws = VxAceWorkspace(target_dir)
        try:
            summary = ws.summary()
            db = ws.load_database()
        except FileNotFoundError:
            raise HttpJsonError(404, "data_file_not_found") from None
        except (VxAceError, MarshalError, ValueError):
            raise HttpJsonError(400, "vxace_parse_error") from None

        stats = build_database_stats(db)
        exe_name, _ = _scan_exe_candidates(target_dir)
        with lock:
            require_open()
            if not is_admin and vxace_ws is not None and _norm_dir_key(vxace_ws.game_dir) != _norm_dir_key(target_dir):
                raise HttpJsonError(403, "readonly_token")
            vxace_ws = ws
            vxace_db_cache = db
            if is_admin:
                record = upsert_library_locked(
                    game_dir=str(target_dir),
                    engine_kind="vxace",
                    title=str(summary.get("game_title") or ""),
                    exe_name=exe_name,
                )
        return _redact(
            {
                "ok": True,
                **summary,
                "summary": summary,
                "library_load_failed": is_admin and record.get("library_load_failed", False),
                "persisted": record["persisted"] if is_admin else None,
                "database_stats": stats,
            }
        )

    def handle_vxace_database(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        kind = _single_query_value(query, "kind", "invalid_kind")
        if kind is None or kind not in _VXACE_DB_KINDS:
            raise HttpJsonError(400, "invalid_kind")
        raw_q = _single_query_value(query, "q", "invalid_query") or ""
        q = _require_text(raw_q, "invalid_query", allow_empty=True, max_len=256).strip()
        offset = _parse_int_query(query, "offset", default=0, low=0, high=100_000)
        limit = _parse_int_query(query, "limit", default=200, low=1, high=5_000)

        with lock:
            require_open()
            ws = require_vxace_locked()
            try:
                if kind == "sounds":
                    records = ws.inspect_system_sounds()
                else:
                    db = get_vxace_db_locked(ws)
                    table = db.get(kind, {})
                    records = [table[k] for k in sorted(table)] if isinstance(table, dict) else list(table)
            except FileNotFoundError:
                raise HttpJsonError(404, "data_file_not_found") from None
            except (VxAceError, MarshalError, ValueError):
                raise HttpJsonError(400, "vxace_parse_error") from None

        q_low = q.lower()
        if q_low:
            matched = []
            for rec in records:
                parts = [
                    str(rec.get("id", "")),
                    str(rec.get("index", "")),
                    str(rec.get("name", "")),
                    str(rec.get("nickname", "")),
                    str(rec.get("description", "")),
                    str(rec.get("label", "")),
                ]
                if q_low in " ".join(parts).lower():
                    matched.append(rec)
        else:
            matched = records

        return _redact(
            {
                "kind": kind,
                "query": q,
                "total": len(matched),
                "offset": offset,
                "limit": limit,
                "items": matched[offset : offset + limit],
            }
        )

    def handle_vxace_save(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        save_name = _require_text(
            _single_query_value(query, "save", "invalid_save"),
            "invalid_save",
            max_len=256,
        )
        with lock:
            require_open()
            ws = require_vxace_locked()
            try:
                result = ws.inspect_save(save_name)
            except FileNotFoundError:
                raise HttpJsonError(404, "save_not_found") from None
            except ValueError:
                raise HttpJsonError(400, "invalid_save") from None
            except (VxAceError, MarshalError):
                raise HttpJsonError(400, "vxace_parse_error") from None
        return _redact(result)

    def handle_vxace_switches(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        save_name = _require_text(
            _single_query_value(query, "save", "invalid_save"),
            "invalid_save",
            max_len=256,
        )
        raw_q = _single_query_value(query, "q", "invalid_query") or ""
        q = _require_text(raw_q, "invalid_query", allow_empty=True, max_len=256)
        only_on = _parse_bool_query(query, "only_on", default=False)
        offset = _parse_int_query(query, "offset", default=0, low=0, high=1_000_000)
        limit = _parse_int_query(query, "limit", default=100, low=1, high=1_000)

        with lock:
            require_open()
            ws = require_vxace_locked()
            try:
                result = ws.query_switches(
                    save_name,
                    query=q,
                    only_on=only_on,
                    offset=offset,
                    limit=limit,
                )
            except FileNotFoundError:
                raise HttpJsonError(404, "save_not_found") from None
            except ValueError:
                raise HttpJsonError(400, "invalid_query_params") from None
            except (VxAceError, MarshalError):
                raise HttpJsonError(400, "vxace_parse_error") from None
        result.setdefault("total", result.get("total_matched", len(result.get("items", []))))
        return _redact(result)

    def handle_vxace_variables(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        save_name = _require_text(
            _single_query_value(query, "save", "invalid_save"),
            "invalid_save",
            max_len=256,
        )
        raw_q = _single_query_value(query, "q", "invalid_query") or ""
        q = _require_text(raw_q, "invalid_query", allow_empty=True, max_len=256)
        non_zero = _parse_bool_query(query, "non_zero", default=False)
        offset = _parse_int_query(query, "offset", default=0, low=0, high=1_000_000)
        limit = _parse_int_query(query, "limit", default=100, low=1, high=1_000)

        with lock:
            require_open()
            ws = require_vxace_locked()
            try:
                result = ws.query_variables(
                    save_name,
                    query=q,
                    non_zero=non_zero,
                    offset=offset,
                    limit=limit,
                )
            except FileNotFoundError:
                raise HttpJsonError(404, "save_not_found") from None
            except ValueError:
                raise HttpJsonError(400, "invalid_query_params") from None
            except (VxAceError, MarshalError):
                raise HttpJsonError(400, "vxace_parse_error") from None
        result.setdefault("total", result.get("total_matched", len(result.get("items", []))))
        return _redact(result)

    def handle_vxace_diff(request: Any) -> dict[str, Any]:
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"save_a", "save_b"}:
            raise HttpJsonError(400, "unknown_field")
        save_a = _require_text(body.get("save_a"), "invalid_save_a", max_len=256)
        save_b = _require_text(body.get("save_b"), "invalid_save_b", max_len=256)

        with lock:
            require_open()
            ws = require_vxace_locked()
            try:
                result = ws.diff_saves(save_a, save_b)
            except FileNotFoundError:
                raise HttpJsonError(404, "save_not_found") from None
            except ValueError:
                raise HttpJsonError(400, "invalid_save") from None
            except (VxAceError, MarshalError):
                raise HttpJsonError(400, "vxace_parse_error") from None
        return _redact(result)

    def handle_vxace_mutate(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=_MAX_MUTATE_BODY_BYTES)
        if body.keys() - {"save", "operations", "dry_run", "expected_game_dir"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "vxace")
            ws = require_vxace_locked(body)
            save_name = _require_text(body.get("save"), "invalid_save", max_len=256)
            operations = body.get("operations")
            if not isinstance(operations, dict):
                raise HttpJsonError(400, "invalid_operations")
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")

            try:
                result = ws.mutate_save(save_name, operations, dry_run=dry_run)
            except FileNotFoundError:
                raise HttpJsonError(404, "save_not_found") from None
            except (ValueError, VxAceError, MarshalError):
                raise HttpJsonError(400, "invalid_mutation") from None

            if result.get("backup_path"):
                rel_bak = _compute_rel_posix(result["backup_path"], ws.game_dir)
                if rel_bak is not None:
                    result["backup_rel_path"] = rel_bak

            _append_audit(
                engine,
                "rpg_vxace_mutate",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(ws.game_dir),
                    "save": save_name,
                    "dry_run": dry_run,
                    "applied": bool(result.get("applied")),
                    "changed": bool(result.get("changed")),
                    "patch_count": int(result.get("patch_count", 0)),
                    "operation_keys": sorted(str(k) for k in operations.keys()),
                    "backup_path": result.get("backup_path"),
                },
            )
            return _redact(result)

    def handle_vxace_wash_names(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"save", "dry_run", "expected_game_dir"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "vxace")
            ws = require_vxace_locked(body)
            save_name = _require_text(body.get("save"), "invalid_save", max_len=256)
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")

            try:
                result = ws.wash_actor_names(save_name, dry_run=dry_run)
            except FileNotFoundError:
                raise HttpJsonError(404, "save_or_actors_not_found") from None
            except (ValueError, VxAceError, MarshalError):
                raise HttpJsonError(400, "wash_names_failed") from None

            if result.get("backup_path"):
                rel_bak = _compute_rel_posix(result["backup_path"], ws.game_dir)
                if rel_bak is not None:
                    result["backup_rel_path"] = rel_bak

            _append_audit(
                engine,
                "rpg_vxace_wash_names",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(ws.game_dir),
                    "save": save_name,
                    "dry_run": dry_run,
                    "applied": bool(result.get("applied")),
                    "changed": bool(result.get("changed")),
                    "name_updates": int(result.get("name_updates", 0)),
                    "nickname_updates": int(result.get("nickname_updates", 0)),
                    "patch_count": int(result.get("patch_count", 0)),
                    "conflict_count": len(result.get("conflicts", [])),
                    "backup_path": result.get("backup_path"),
                },
            )
            return _redact(result)

    def handle_vxace_sounds(request: Any) -> dict[str, Any]:
        nonlocal vxace_db_cache
        require_admin(request)
        body = read_json_body(request, max_bytes=65_536)
        if body.keys() - {"updates", "dry_run", "sync_dataex", "sync_dataex_large", "expected_game_dir"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "vxace")
            ws = require_vxace_locked(body)
            updates = body.get("updates")
            if not isinstance(updates, list) or len(updates) > 128:
                raise HttpJsonError(400, "invalid_updates")
            for item in updates:
                if not isinstance(item, dict):
                    raise HttpJsonError(400, "invalid_updates")
                if item.keys() - _SOUND_UPDATE_KEYS:
                    raise HttpJsonError(400, "unknown_field")
                if "mute" in item:
                    _require_bool(item["mute"], "invalid_mute")
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")
            sync_dataex = _require_bool(body.get("sync_dataex", True), "invalid_sync_dataex")
            sync_dataex_large = _require_bool(body.get("sync_dataex_large", False), "invalid_sync_dataex_large")

            try:
                result = ws.mutate_system_sounds(
                    updates,
                    dry_run=dry_run,
                    sync_dataex=sync_dataex,
                    sync_dataex_large=sync_dataex_large,
                )
            except FileNotFoundError:
                raise HttpJsonError(404, "system_data_not_found") from None
            except (ValueError, VxAceError, MarshalError):
                raise HttpJsonError(400, "invalid_sound_updates") from None

            if result.get("backup_path"):
                rel_bak = _compute_rel_posix(result["backup_path"], ws.game_dir)
                if rel_bak is not None:
                    result["backup_rel_path"] = rel_bak

            result["backup_rel_paths"] = [
                rel for path in result["backup_paths"]
                if (rel := _compute_rel_posix(path, ws.game_dir)) is not None
            ]
            if result.get("applied"):
                vxace_db_cache = None

            _append_audit(
                engine,
                "rpg_vxace_sounds",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(ws.game_dir),
                    "dry_run": dry_run,
                    "applied": bool(result.get("applied")),
                    "changed": bool(result.get("changed")),
                    "patch_count": int(result.get("patch_count", 0)),
                    "updated_indices": sorted({item["index"] for item in updates if type(item.get("index")) is int}),
                    "backup_path": result.get("backup_path"),
                    "backup_rel_paths": result["backup_rel_paths"],
                    "partial": result["partial"],
                    "dataex_action": (result.get("dataex_sync") or {}).get("action"),
                },
            )
            return _redact(result)

    def handle_vxace_backups(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        limit = _parse_int_query(query, "limit", default=30, low=1, high=200)
        with lock:
            require_open()
            ws = require_vxace_locked()
            items = ws.list_backups(limit=limit)
        return _redact({"items": items})

    def handle_vxace_restore(request: Any) -> dict[str, Any]:
        nonlocal vxace_db_cache
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"backup_rel_path", "backup_rel_paths", "dry_run", "expected_game_dir"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "vxace")
            ws = require_vxace_locked(body)
            batch = "backup_rel_paths" in body
            if batch == ("backup_rel_path" in body):
                raise HttpJsonError(400, "invalid_backup_path")
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")

            try:
                if batch:
                    paths = body["backup_rel_paths"]
                    if not isinstance(paths, list) or not paths:
                        raise HttpJsonError(400, "invalid_backup_path")
                    for path in paths:
                        _require_text(path, "invalid_backup_path", max_len=1024)
                    result = ws.restore_backups(paths, dry_run=dry_run)
                else:
                    path = _require_text(body["backup_rel_path"], "invalid_backup_path", max_len=1024)
                    result = ws.restore_backup(path, dry_run=dry_run)
            except FileNotFoundError:
                raise HttpJsonError(404, "backup_not_found") from None
            except (MarshalError, VxAceError, OSError):
                raise HttpJsonError(400, "restore_failed") from None
            except ValueError:
                raise HttpJsonError(400, "invalid_backup_path") from None

            items = result["items"] if batch else [result]
            if any(item["scope"] == "data" and item["restored"] for item in items):
                vxace_db_cache = None

            _append_audit(
                engine,
                "rpg_vxace_restore",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(ws.game_dir),
                    **result,
                },
            )
            return _redact(result)

    def handle_vxace_live(request: Any) -> dict[str, Any]:
        with lock:
            require_open()
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)

        raw_pid = _single_query_value(query, "pid", "invalid_pid")
        target_pid: int | None = None
        if raw_pid is not None and raw_pid != "":
            cleaned_pid = raw_pid.strip()
            if len(cleaned_pid) > 10 or not _DIGITS_RE.fullmatch(cleaned_pid):
                raise HttpJsonError(400, "invalid_pid")
            parsed_pid = int(cleaned_pid)
            if not (1 <= parsed_pid <= 0xFFFFFFFF):
                raise HttpJsonError(400, "invalid_pid")
            target_pid = parsed_pid

        include_route = _parse_bool_query(query, "include_route", default=False)

        raw_goal = _single_query_value(query, "goal", "invalid_goal")
        goal_tuple: tuple[int, int] | None = None
        if raw_goal is not None and raw_goal != "":
            if not _GOAL_COORD_RE.fullmatch(raw_goal):
                raise HttpJsonError(400, "invalid_goal")
            gx_s, gy_s = raw_goal.split(",", 1)
            goal_tuple = (int(gx_s), int(gy_s))

        with lock:
            require_open()
            ws = vxace_ws
        if ws is None:
            raise HttpJsonError(400, "vxace_not_open")
        game_dir = ws.game_dir

        # 按需懒导入 vxace_live，保持零强制 jizaihou 依赖与禁用插件不导入语义
        from .vxace_live import VxAceLiveError, VxAceLiveProbe, find_vxace_processes

        if target_pid is None:
            finder = vxace_process_finder if vxace_process_finder is not None else find_vxace_processes
            try:
                procs = finder()
            except HttpJsonError:
                raise
            except (
                VxAceLiveError,
                ModuleNotFoundError,
                ImportError,
                PermissionError,
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
            ):
                raise HttpJsonError(503, "vxace_live_unavailable") from None
            if not isinstance(procs, list):
                raise HttpJsonError(503, "vxace_live_unavailable")
            if len(procs) == 0:
                raise HttpJsonError(404, "vxace_process_not_found")
            if len(procs) > 1:
                raise HttpJsonError(409, "multiple_vxace_processes")
            first = procs[0]
            cand_pid = first.get("pid") if isinstance(first, dict) else None
            if type(cand_pid) is not int or not (1 <= cand_pid <= 0xFFFFFFFF):
                raise HttpJsonError(503, "vxace_live_unavailable")
            target_pid = cand_pid

        probe_factory = vxace_live_probe_factory if vxace_live_probe_factory is not None else VxAceLiveProbe
        try:
            with probe_factory(target_pid, game_dir=game_dir) as probe:
                overview = probe.get_overview(
                    include_route=include_route,
                    goal=goal_tuple,
                )
        except HttpJsonError:
            raise
        except (
            VxAceLiveError,
            VxAceError,
            MarshalError,
            ModuleNotFoundError,
            ImportError,
            PermissionError,
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
        ):
            raise HttpJsonError(503, "vxace_live_unavailable") from None

        if not isinstance(overview, dict):
            raise HttpJsonError(503, "vxace_live_unavailable")
        return _redact(overview)

    def _resolve_readonly_vxace_dir_locked(raw_game_dir: str | None) -> tuple[Path, bool]:
        """解析只读 VX Ace 目录：严格拦截 UNC/设备路径与非法软链，兼容 MTool 只读联接包装。"""
        if raw_game_dir is None or raw_game_dir.strip() == "":
            if vxace_ws is not None:
                return vxace_ws.game_dir, False
            raise HttpJsonError(400, "game_dir_required")

        cleaned = _strip_user_path_quotes(raw_game_dir, "invalid_game_dir")
        if _is_unc_or_device_path(cleaned):
            raise HttpJsonError(400, "invalid_game_dir")
        try:
            expanded = Path(cleaned).expanduser()
        except (OSError, RuntimeError, ValueError):
            raise HttpJsonError(400, "invalid_game_dir") from None
        if _is_unc_or_device_path(str(expanded)):
            raise HttpJsonError(400, "invalid_game_dir")
        try:
            exists_link = os.path.lexists(expanded)
        except OSError:
            raise HttpJsonError(400, "invalid_game_dir") from None
        if not exists_link:
            raise HttpJsonError(404, "game_dir_not_found")

        # 懒导入 vxace_live.resolve_readonly_game_dir，确保禁用插件时零导入
        from .vxace_live import resolve_readonly_game_dir

        ro_info = resolve_readonly_game_dir(expanded)
        if ro_info is not None:
            resolved_ro = Path(ro_info["resolved_game_dir"])
            if _is_unc_or_device_path(str(resolved_ro)):
                raise HttpJsonError(400, "invalid_game_dir")
            return resolved_ro, bool(ro_info["via_symlink_wrapper"])

        if _is_link_or_junction_path(expanded):
            raise HttpJsonError(400, "symlink_not_allowed")

        try:
            candidate = expanded.resolve(strict=True)
            if _is_unc_or_device_path(str(candidate)):
                raise HttpJsonError(400, "invalid_game_dir")
            is_file = candidate.is_file()
            is_dir = candidate.is_dir() if not is_file else False
        except HttpJsonError:
            raise
        except (OSError, ValueError):
            raise HttpJsonError(400, "invalid_game_dir") from None

        if is_file:
            target_dir = _resolve_file_to_game_dir(candidate)
        elif is_dir:
            target_dir = _resolve_dir_to_game_dir(candidate)
        else:
            raise HttpJsonError(404, "game_dir_not_found")

        try:
            if _is_link_or_junction_path(target_dir):
                raise HttpJsonError(400, "symlink_not_allowed")
            resolved = target_dir.resolve(strict=True)
            if _is_unc_or_device_path(str(resolved)) or not resolved.is_dir():
                raise HttpJsonError(400, "invalid_game_dir")
        except HttpJsonError:
            raise
        except OSError:
            raise HttpJsonError(400, "invalid_game_dir") from None
        return resolved, False

    def handle_vxace_map_routes(request: Any) -> dict[str, Any]:
        with lock:
            require_open()
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)

        raw_game_dir = _single_query_value(query, "game_dir", "invalid_game_dir")
        map_id = _parse_required_int_query(query, "map_id", error_code="invalid_map_id", low=1, high=9999)
        x = _parse_required_int_query(query, "x", error_code="invalid_coord", low=0, high=9999)
        y = _parse_required_int_query(query, "y", error_code="invalid_coord", low=0, high=9999)
        to_x = _parse_optional_int_query(query, "to_x", error_code="invalid_goal", low=0, high=9999)
        to_y = _parse_optional_int_query(query, "to_y", error_code="invalid_goal", low=0, high=9999)
        to_event_id = _parse_optional_int_query(
            query, "to_event_id", error_code="invalid_goal", low=1, high=999_999
        )
        max_routes = _parse_int_query(query, "max_routes", default=16, low=0, high=64)

        if (to_x is None) != (to_y is None):
            raise HttpJsonError(400, "invalid_goal")
        if to_event_id is not None and to_x is not None:
            raise HttpJsonError(400, "invalid_goal")

        with lock:
            require_open()
            target_dir, via_wrapper = _resolve_readonly_vxace_dir_locked(raw_game_dir)

        # 按需懒导入 vxace_map，保持禁用插件零导入
        from .vxace_map import analyze_map_routes, load_vxace_map

        goal: tuple[int, int] | None = (to_x, to_y) if (to_x is not None and to_y is not None) else None
        target_event_info: dict[str, Any] | None = None
        try:
            if to_event_id is not None:
                map_data = load_vxace_map(target_dir, map_id)
                matched_ev = next((ev for ev in map_data.events if ev.id == to_event_id), None)
                if matched_ev is None:
                    raise HttpJsonError(404, "event_not_found")
                goal = (matched_ev.x, matched_ev.y)
                target_event_info = {
                    "event_id": matched_ev.id,
                    "name": matched_ev.name,
                    "x": matched_ev.x,
                    "y": matched_ev.y,
                }
            result = analyze_map_routes(
                target_dir,
                map_id,
                (x, y),
                goal=goal,
                max_transfer_routes=max_routes,
            )
        except HttpJsonError:
            raise
        except FileNotFoundError:
            raise HttpJsonError(404, "data_file_not_found") from None
        except (VxAceError, MarshalError):
            raise HttpJsonError(400, "vxace_parse_error") from None
        except ValueError as exc:
            if "symlink" in str(exc).lower() or "junction" in str(exc).lower():
                raise HttpJsonError(400, "symlink_not_allowed") from None
            raise HttpJsonError(400, "invalid_query_params") from None

        payload: dict[str, Any] = {
            "ok": True,
            "game_dir": str(target_dir),
            "via_symlink_wrapper": via_wrapper,
            **result,
        }
        if target_event_info is not None:
            payload["target_event"] = target_event_info
        return _redact(payload)

    def handle_vxace_scout(request: Any) -> dict[str, Any]:
        with lock:
            require_open()
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)

        raw_game_dir = _single_query_value(query, "game_dir", "invalid_game_dir")
        map_id = _parse_required_int_query(query, "map_id", error_code="invalid_map_id", low=1, high=9999)
        depth = _parse_int_query(query, "depth", default=1, low=0, high=3)
        max_maps = _parse_int_query(query, "max_maps", default=12, low=1, high=24)
        raw_q = _single_query_value(query, "query", "invalid_query")
        query_text: str | None = None
        if raw_q is not None and raw_q != "":
            query_text = _require_text(raw_q, "invalid_query", allow_empty=True, max_len=256).strip() or None

        raw_save = _single_query_value(query, "save_name", "invalid_save_name")
        save_name: str | None = None
        if raw_save is not None and raw_save != "":
            save_name = _require_text(raw_save, "invalid_save_name", max_len=256).strip()

        x = _parse_optional_int_query(query, "x", error_code="invalid_coord", low=0, high=9999)
        y = _parse_optional_int_query(query, "y", error_code="invalid_coord", low=0, high=9999)
        if (x is None) != (y is None):
            raise HttpJsonError(400, "invalid_coord")
        start_pt: tuple[int, int] | None = (x, y) if (x is not None and y is not None) else None

        with lock:
            require_open()
            target_dir, via_wrapper = _resolve_readonly_vxace_dir_locked(raw_game_dir)

        # 按需懒导入 vxace_scout，默认绝不读取 CommonEvents.rvdata2（防大图卡死）
        from .vxace_scout import scout_vxace_maps

        try:
            result = scout_vxace_maps(
                target_dir,
                map_id,
                start=start_pt,
                depth=depth,
                max_maps=max_maps,
                queries=query_text,
                save=save_name,
                common_event_ids=None,
            )
        except FileNotFoundError as exc:
            if save_name is not None and "save file" in str(exc).lower():
                raise HttpJsonError(404, "save_not_found") from None
            raise HttpJsonError(404, "data_file_not_found") from None
        except (VxAceError, MarshalError):
            raise HttpJsonError(400, "vxace_parse_error") from None
        except ValueError as exc:
            msg_low = str(exc).lower()
            if "symlink" in msg_low or "junction" in msg_low:
                raise HttpJsonError(400, "symlink_not_allowed") from None
            if save_name is not None and ("filename" in msg_low or "save" in msg_low):
                raise HttpJsonError(400, "invalid_save_name") from None
            raise HttpJsonError(400, "invalid_query_params") from None

        return _redact(
            {
                "ok": True,
                "via_symlink_wrapper": via_wrapper,
                **result,
            }
        )

    def handle_vxace_doctor(request: Any) -> dict[str, Any]:
        with lock:
            require_open()
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)

        raw_game_dir = _single_query_value(query, "game_dir", "invalid_game_dir")
        raw_save = _single_query_value(query, "save_name", "invalid_save_name")
        save_name: str | None = None
        if raw_save is not None and raw_save != "":
            save_name = _require_text(raw_save, "invalid_save_name", max_len=256).strip()
        include_live = _parse_bool_query(query, "include_live", default=True)

        with lock:
            require_open()
            target_dir, via_wrapper = _resolve_readonly_vxace_dir_locked(raw_game_dir)

        # 按需懒导入 vxace_doctor，保持禁用插件零导入
        from .vxace_doctor import VxAceDoctorError, run_vxace_doctor

        runner = vxace_doctor_runner if vxace_doctor_runner is not None else run_vxace_doctor
        try:
            report = runner(
                target_dir,
                save_name=save_name,
                include_live=include_live,
            )
        except HttpJsonError:
            raise
        except VxAceDoctorError as exc:
            code = exc.code if isinstance(exc.code, str) and exc.code else "vxace_doctor_error"
            if code == "file_not_found":
                raise HttpJsonError(404, "file_not_found") from None
            if code == "process_probe_error":
                raise HttpJsonError(503, "process_probe_error") from None
            if code in ("unsafe_path", "invalid_path"):
                raise HttpJsonError(400, "invalid_game_dir") from None
            raise HttpJsonError(400, code) from None
        except (VxAceError, MarshalError):
            raise HttpJsonError(400, "vxace_parse_error") from None

        if not isinstance(report, dict):
            raise HttpJsonError(503, "vxace_doctor_error")
        if via_wrapper and not report.get("via_symlink_wrapper"):
            report = {**report, "via_symlink_wrapper": True}
        return _redact(report)

    def handle_library(_request: Any) -> dict[str, Any]:
        with lock:
            require_open()
            if not library_ready_locked():
                return {"items": [], "library_load_failed": True, "persisted": False}
            items = [dict(item) for item in library_items]
        return _redact({"items": items})

    def handle_library_remove(request: Any) -> dict[str, Any]:
        nonlocal library_items
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir"}:
            raise HttpJsonError(400, "unknown_field")
        cleaned_dir = _strip_user_path_quotes(body.get("game_dir"), "invalid_game_dir")
        if _is_unc_or_device_path(cleaned_dir):
            raise HttpJsonError(400, "invalid_game_dir")

        match_keys = {_norm_dir_key(cleaned_dir)}
        try:
            expanded = Path(cleaned_dir).expanduser()
            if _is_unc_or_device_path(str(expanded)):
                raise HttpJsonError(400, "invalid_game_dir")
            resolved = expanded.resolve()
            match_keys.add(_norm_dir_key(resolved))
            if resolved.is_file():
                match_keys.add(_norm_dir_key(_resolve_file_to_game_dir(resolved)))
            elif resolved.is_dir():
                match_keys.add(_norm_dir_key(_resolve_dir_to_game_dir(resolved)))
        except HttpJsonError:
            raise
        except (OSError, ValueError):
            pass

        with lock:
            require_open()
            if not library_ready_locked():
                raise HttpJsonError(503, "library_load_failed")
            updated = [it for it in library_items if _norm_dir_key(it["game_dir"]) not in match_keys]
            removed = len(updated) != len(library_items)
            if removed:
                try:
                    _save_library_file(library_path, updated)
                except OSError:
                    raise HttpJsonError(500, "library_persist_failed") from None
                library_items = updated
            _append_audit(
                engine,
                "rpg_library_remove",
                {"plugin": PLUGIN_NAME, "game_dir": cleaned_dir, "removed": removed},
            )
            items = [dict(item) for item in library_items]
        return _redact({"removed": removed, "items": items})

    def handle_detect(request: Any) -> dict[str, Any]:
        is_admin = getattr(request, "token_role", None) == "admin"
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir"}:
            raise HttpJsonError(400, "unknown_field")
        with lock:
            require_open()
        target_dir = _normalize_user_game_dir(body.get("game_dir"))

        detected = detect_game_directory(target_dir)
        with lock:
            require_open()
            existing = find_library_entry_locked(target_dir)
            last_port = existing["last_port"] if existing is not None else None
            if is_admin and detected["engine"] != "unknown":
                record = upsert_library_locked(
                    game_dir=str(target_dir),
                    engine_kind=detected["engine"],
                    title=detected["game_title"],
                    exe_name=detected["exe_name"],
                    last_port=last_port,
                )
                detected["library_load_failed"] = record.get("library_load_failed", False)
                detected["persisted"] = record["persisted"]
                last_port = record["last_port"]

        return _redact({**detected, "last_port": last_port})

    def handle_mvmz_connect(request: Any) -> dict[str, Any]:
        nonlocal mvmz_session, mvmz_adapter, mvmz_ws_url, mvmz_detect
        is_admin = getattr(request, "token_role", None) == "admin"
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"ws_url", "port", "timeout"}:
            raise HttpJsonError(400, "unknown_field")

        has_ws = "ws_url" in body and body["ws_url"] is not None
        has_port = "port" in body and body["port"] is not None
        if has_ws == has_port:
            raise HttpJsonError(400, "ws_url_or_port_required")

        timeout = _require_number(body.get("timeout", 3.0), "invalid_timeout", low=0.1, high=15.0)
        if has_ws:
            target_ws_url = _validate_loopback_ws_url(body["ws_url"])
        else:
            port = _require_int(body["port"], "invalid_port", low=1, high=65535)
            target_ws_url = discover_loopback_ws_for_port(port, timeout)

        with lock:
            require_open()
            if not is_admin and (mvmz_adapter is not None or mvmz_session is not None):
                if mvmz_ws_url != target_ws_url:
                    raise HttpJsonError(403, "readonly_token")
                if mvmz_adapter is not None:
                    try:
                        detect_info = mvmz_adapter.detect_engine()
                    except (MvMzError, OSError, RuntimeError, ValueError):
                        raise HttpJsonError(503, "cdp_connect_failed") from None
                    mvmz_detect = detect_info
                    return _redact(
                        {
                            "connected": True,
                            "ws_url": target_ws_url,
                            "engine_info": detect_info,
                            **detect_info,
                        }
                    )
            new_session: Any | None = None
            try:
                new_session, new_adapter = open_mvmz_connection(target_ws_url, timeout)
                detect_info = new_adapter.detect_engine()
            except HttpJsonError:
                _close_session(new_session)
                raise
            except (MvMzError, OSError, RuntimeError, ValueError):
                _close_session(new_session)
                raise HttpJsonError(503, "cdp_connect_failed") from None

            old_session = mvmz_session
            mvmz_session = new_session
            mvmz_adapter = new_adapter
            mvmz_ws_url = target_ws_url
            mvmz_detect = detect_info
        _close_session(old_session)

        return _redact(
            {
                "connected": True,
                "ws_url": target_ws_url,
                "engine_info": detect_info,
                **detect_info,
            }
        )

    def handle_mvmz_inspect(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        section = _single_query_value(query, "section", "invalid_section") or "overview"
        if section not in _MVMZ_INSPECT_SECTIONS:
            raise HttpJsonError(400, "invalid_section")
        raw_q = _single_query_value(query, "q", "invalid_query") or ""
        q = _require_text(raw_q, "invalid_query", allow_empty=True, max_len=256)

        with lock:
            require_open()
            adapter = require_mvmz_locked()
            try:
                if section == "overview":
                    data = {"section": "overview", **adapter.get_overview()}
                elif section == "maps":
                    maps = adapter.list_maps()
                    data = {"section": "maps", "count": len(maps), "maps": maps, "items": maps}
                elif section == "inventory":
                    inv = adapter.list_inventory()
                    data = {"section": "inventory", **inv, "inventory": inv}
                elif section == "actors":
                    actors = adapter.list_actors()
                    data = {"section": "actors", "count": len(actors), "actors": actors, "items": actors}
                elif section == "switches":
                    only_on = _parse_bool_query(query, "only_on", default=False)
                    offset = _parse_int_query(query, "offset", default=0, low=0, high=999_999)
                    limit = _parse_int_query(query, "limit", default=100, low=1, high=1_000)
                    data = {
                        "section": "switches",
                        **adapter.query_switches(query=q, only_on=only_on, offset=offset, limit=limit),
                    }
                elif section == "variables":
                    non_zero = _parse_bool_query(query, "non_zero", default=False)
                    offset = _parse_int_query(query, "offset", default=0, low=0, high=999_999)
                    limit = _parse_int_query(query, "limit", default=100, low=1, high=1_000)
                    data = {
                        "section": "variables",
                        **adapter.query_variables(query=q, non_zero=non_zero, offset=offset, limit=limit),
                    }
                else:
                    kind = _single_query_value(query, "kind", "invalid_kind") or "items"
                    if kind not in _MVMZ_CATALOG_KINDS:
                        raise HttpJsonError(400, "invalid_kind")
                    limit = _parse_int_query(query, "limit", default=200, low=1, high=5_000)
                    items = adapter.list_catalog(kind, query=q, limit=limit)
                    data = {
                        "section": "catalog",
                        "kind": kind,
                        "query": q,
                        "limit": limit,
                        "count": len(items),
                        "items": items,
                    }
            except HttpJsonError:
                raise
            except MvMzError as exc:
                if str(exc).startswith("CDP evaluation failed"):
                    raise HttpJsonError(503, "cdp_eval_failed") from None
                raise HttpJsonError(400, "mvmz_inspect_failed") from None
        return _redact(data)

    def handle_mvmz_mutate(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=_MAX_MUTATE_BODY_BYTES)
        if body.keys() - {"operations", "dry_run"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "mvmz")
            adapter = require_mvmz_locked()
            operations = body.get("operations")
            if not isinstance(operations, dict):
                raise HttpJsonError(400, "invalid_operations")
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")

            try:
                result = adapter.apply_mutations(operations, dry_run=dry_run)
            except MvMzError as exc:
                if str(exc).startswith("CDP evaluation failed"):
                    raise HttpJsonError(503, "cdp_eval_failed") from None
                raise HttpJsonError(400, "invalid_mutation") from None

            _append_audit(
                engine,
                "rpg_mvmz_mutate",
                {
                    "plugin": PLUGIN_NAME,
                    "ws_url": mvmz_ws_url,
                    "dry_run": dry_run,
                    "count": int(result.get("count", 0)),
                    "partial": bool(result.get("partial")),
                    "applied": result["applied"],
                    "failed": result.get("failed"),
                    "operation_keys": sorted(str(k) for k in operations.keys()),
                },
            )
            return _redact(result)

    def handle_mvmz_scan(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        raw_ports = _single_query_value(query, "ports", "invalid_ports")

        ports: list[int] = []
        if raw_ports is not None and raw_ports.strip() != "":
            parts = [seg.strip() for seg in raw_ports.split(",")]
            if not parts or len(parts) > _MAX_SCAN_PORTS:
                raise HttpJsonError(400, "invalid_ports")
            seen_ports: set[int] = set()
            for seg in parts:
                if not seg or len(seg) > 6 or not _DIGITS_RE.fullmatch(seg):
                    raise HttpJsonError(400, "invalid_ports")
                pval = int(seg)
                if not (1 <= pval <= 65535):
                    raise HttpJsonError(400, "invalid_ports")
                if pval not in seen_ports:
                    seen_ports.add(pval)
                    ports.append(pval)
            with lock:
                require_open()
        else:
            with lock:
                require_open()
                candidates_ports: list[int] = list(_DEFAULT_SCAN_PORTS)
                for item in library_items or []:
                    lp = item.get("last_port")
                    if type(lp) is int and 1 <= lp <= 65535:
                        candidates_ports.append(lp)
                if mvmz_ws_url:
                    try:
                        cur_port = urlsplit(mvmz_ws_url).port
                        if type(cur_port) is int and 1 <= cur_port <= 65535:
                            candidates_ports.append(cur_port)
                    except ValueError:
                        pass
            ports = list(dict.fromkeys(candidates_ports))[:_MAX_SCAN_PORTS]

        discover = getattr(engine, "discover_cdp_targets", None)
        if not callable(discover):
            return _redact(
                {
                    "ports_scanned": ports,
                    "targets": [],
                    "warning": "cdp_discovery_unavailable",
                }
            )

        open_ports = _probe_open_loopback_ports(ports, timeout=_PROBE_PORT_TIMEOUT_SEC)
        if not open_ports:
            return _redact({"ports_scanned": ports, "targets": []})

        try:
            found = discover(open_ports, timeout=0.8)
        except (OSError, RuntimeError, ValueError):
            return _redact(
                {
                    "ports_scanned": ports,
                    "targets": [],
                    "warning": "cdp_discovery_unavailable",
                }
            )

        targets: list[dict[str, Any]] = []
        seen_ws: set[str] = set()
        if isinstance(found, list):
            for item in found:
                if not isinstance(item, dict) or item.get("reason_code") or item.get("error"):
                    continue
                raw_ws = item.get("webSocketDebuggerUrl") or item.get("ws_url")
                if not isinstance(raw_ws, str):
                    continue
                try:
                    safe_ws = _validate_loopback_ws_url(raw_ws)
                except HttpJsonError:
                    continue
                if safe_ws in seen_ws:
                    continue
                item_type = str(item.get("type") or "")
                item_url = str(item.get("url") or "")
                item_title = str(item.get("title") or "")
                if _is_filtered_cdp_target(item_type, item_url, item_title):
                    continue
                t_low = item_type.lower()
                u_low = item_url.lower()
                if t_low == "page" and "index.html" in u_low:
                    priority = 0
                elif t_low == "page":
                    priority = 1
                else:
                    priority = 2
                parsed_port = urlsplit(safe_ws).port
                seen_ws.add(safe_ws)
                targets.append(
                    {
                        "port": parsed_port,
                        "title": item_title,
                        "url": item_url,
                        "ws_url": safe_ws,
                        "type": item_type,
                        "priority": priority,
                    }
                )

        targets.sort(key=lambda t: (t["priority"], t["port"] or 0, t["title"].lower(), t["ws_url"]))
        return _redact({"ports_scanned": ports, "targets": targets})

    def handle_mvmz_launch(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir", "exe_name", "port", "dry_run"}:
            raise HttpJsonError(400, "unknown_field")

        with lock:
            require_open()
            require_armed_locked(request, "mvmz")

            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")
            target_dir = _normalize_user_game_dir(body.get("game_dir"))

            detected = detect_game_directory(target_dir)
            engine_kind = detected["engine"]
            if engine_kind not in ("mv", "mz"):
                raise HttpJsonError(400, "not_mvmz_game_dir")

            if "exe_name" in body and body["exe_name"] is not None:
                exe_name = _validate_single_exe_name(body["exe_name"])
            else:
                if not detected["exe_name"]:
                    raise HttpJsonError(404, "exe_not_found")
                exe_name = _validate_single_exe_name(detected["exe_name"])

            exe_candidate = target_dir / exe_name
            if exe_candidate.is_symlink():
                raise HttpJsonError(400, "invalid_exe_name")
            if not exe_candidate.exists() or not exe_candidate.is_file():
                raise HttpJsonError(404, "exe_not_found")
            try:
                exe_path = exe_candidate.resolve()
            except OSError:
                raise HttpJsonError(400, "invalid_exe_name") from None
            if exe_path.parent != target_dir:
                raise HttpJsonError(400, "invalid_exe_name")

            if "port" in body and body["port"] is not None:
                chosen_port = _require_int(body["port"], "invalid_port", low=1024, high=65535)
            else:
                chosen_port = _find_free_loopback_port(19222, 19299)

            args = [
                str(exe_path),
                f"--remote-debugging-port={chosen_port}",
                "--remote-debugging-address=127.0.0.1",
            ]

            if dry_run:
                _append_audit(
                    engine,
                    "rpg_mvmz_launch",
                    {
                        "plugin": PLUGIN_NAME,
                        "game_dir": str(target_dir),
                        "engine": engine_kind,
                        "exe_name": exe_name,
                        "port": chosen_port,
                        "dry_run": True,
                        "launched": False,
                        "pid": None,
                        "auto_backup_watching": False,
                    },
                )
                return _redact(
                    {
                        "launched": False,
                        "dry_run": True,
                        "pid": None,
                        "port": chosen_port,
                        "exe_name": exe_name,
                        "exe_path": str(exe_path),
                        "game_dir": str(target_dir),
                        "engine": engine_kind,
                        "args": args,
                        "launch_warnings": detected["launch_warnings"],
                        "auto_backup_watching": False,
                    }
                )

            try:
                if process_launcher is not None:
                    proc = process_launcher(list(args), target_dir)
                    pid = getattr(proc, "pid", None)
                else:
                    pid = _spawn_detached_process(args, target_dir)
            except Exception:
                raise HttpJsonError(503, "launch_failed") from None

            auto_backup_watching = ensure_auto_backup_watching_for_launch_locked(target_dir)

            record = upsert_library_locked(
                game_dir=str(target_dir),
                engine_kind=engine_kind,
                title=detected["game_title"],
                exe_name=exe_name,
                last_port=chosen_port,
            )
            _append_audit(
                engine,
                "rpg_mvmz_launch",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(target_dir),
                    "engine": engine_kind,
                    "exe_name": exe_name,
                    "port": chosen_port,
                    "dry_run": False,
                    "launched": True,
                    "pid": pid,
                    "auto_backup_watching": auto_backup_watching,
                },
            )
            return _redact(
                {
                    "launched": True,
                    "dry_run": False,
                    "pid": pid,
                    "port": chosen_port,
                    "exe_name": exe_name,
                    "library_load_failed": record.get("library_load_failed", False),
                    "persisted": record["persisted"],
                    "exe_path": str(exe_path),
                    "game_dir": str(target_dir),
                    "engine": engine_kind,
                    "args": args,
                    "launch_warnings": detected["launch_warnings"],
                    "auto_backup_watching": auto_backup_watching,
                }
            )

    def handle_mvmz_jct(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        app_name = _single_query_value(query, "app_name", "invalid_app_name") or "rpgmaker_mvmz"
        author = _single_query_value(query, "author", "invalid_author") or "zanex-dev"
        notes = _single_query_value(query, "notes", "invalid_notes") or ""
        with lock:
            require_open()
        try:
            bundle = build_mvmz_jct_bundle(app_name=app_name, author=author, notes=notes)
        except MvMzError:
            raise HttpJsonError(400, "invalid_jct_params") from None
        return _redact(bundle)

    # ------------------------------------------------------------------
    # 存档自动备份路由处理器（VX Ace / MV / MZ 通用，外部隔离目录）
    # ------------------------------------------------------------------

    def ensure_auto_backup_watching_for_launch_locked(target_dir: Path) -> bool:
        """启动游戏后按需联动守护：仅当 rpg_auto_backup.json 中已启用 enabled=True 时激活 watcher（否则 0 写盘 0 线程）。"""
        nonlocal auto_backup_entries
        if auto_backup_config_path is not None:
            try:
                if os.path.lexists(auto_backup_config_path):
                    reloaded = _load_auto_backup_config_file(auto_backup_config_path, initial=False)
                    if reloaded is not None:
                        auto_backup_entries = reloaded
            except OSError:
                pass

        entries_map = auto_backup_entries if auto_backup_entries is not None else {}
        entry = entries_map.get(_norm_dir_key(target_dir))
        if entry is None or entry["policy"].get("enabled") is not True:
            return False

        from .save_backup import SaveBackupError

        try:
            safe_dir = _resolve_auto_backup_game_dir(str(target_dir))
            broot = compute_backup_root_locked(safe_dir)
            watcher = get_backup_watcher_locked()
            status_after = watcher.configure_game(safe_dir, broot, entry["policy"])
            return bool(status_after.get("watcher_running"))
        except (HttpJsonError, SaveBackupError, OSError):
            logging.getLogger(__name__).warning(
                "Failed to auto-activate save backup watcher on game launch for %s",
                target_dir,
            )
            return False

    def _build_auto_backup_summary_locked(
        target_dir: Path | None,
        *,
        limit: int = 30,
        save_name: str | None = None,
    ) -> dict[str, Any]:
        from .save_backup import SaveAutoBackupStore, SaveBackupError, SaveBackupPolicy

        config_ok = auto_backup_ready_locked()
        entries_map = auto_backup_entries if config_ok and auto_backup_entries is not None else {}

        watcher_running = False
        watcher_games: dict[str, dict[str, Any]] = {}
        if backup_watcher is not None:
            w_status = backup_watcher.get_status()
            watcher_running = bool(w_status.get("running", False))
            watcher_games = dict(w_status.get("games") or {})

        games_summary: dict[str, dict[str, Any]] = {}
        for rec in entries_map.values():
            gdir_str = rec["game_dir"]
            if gdir_str in watcher_games:
                games_summary[gdir_str] = watcher_games[gdir_str]
            else:
                games_summary[gdir_str] = {
                    "game_dir": gdir_str,
                    "backup_root": rec.get("backup_root"),
                    "policy": dict(rec["policy"]),
                    "enabled": bool(rec["policy"].get("enabled", False)),
                    "watcher_running": False,
                }
        for gdir_str, winfo in watcher_games.items():
            if gdir_str not in games_summary:
                games_summary[gdir_str] = winfo

        enabled_count = sum(1 for item in games_summary.values() if item.get("enabled"))
        base_payload: dict[str, Any] = {
            "config_load_failed": not config_ok,
            "watcher_running": watcher_running,
            "configured_game_count": len(games_summary),
            "enabled_game_count": enabled_count,
            "games": games_summary,
        }

        if target_dir is None:
            default_policy = SaveBackupPolicy().to_dict()
            return {
                **base_payload,
                "game_dir": None,
                "backup_root": None,
                "configured": False,
                "engine": None,
                "supported": False,
                "save_dir": None,
                "save_dir_exists": False,
                "save_in_root": False,
                "save_count": 0,
                "policy": default_policy,
                "enabled": False,
                "snapshot_count": 0,
                "total_bytes": 0,
                "latest_snapshot": None,
                "snapshots": [],
                "items": [],
                "last_scan_at": None,
                "last_backup_at": None,
                "last_error": None,
                "scan_runs": 0,
            }

        key = _norm_dir_key(target_dir)
        entry = entries_map.get(key)
        policy_obj = SaveBackupPolicy.from_dict(entry["policy"]) if entry is not None else SaveBackupPolicy()
        backup_root = compute_backup_root_locked(target_dir)

        store: SaveAutoBackupStore | None = None
        if backup_watcher is not None:
            try:
                store = backup_watcher.get_store(target_dir)
            except SaveBackupError:
                store = None
        if store is None:
            store = SaveAutoBackupStore(target_dir, backup_root, policy=policy_obj)

        st = store.status()
        snaps = store.list_snapshots(limit=limit, save_name=save_name)
        return {
            **base_payload,
            **st,
            "configured": entry is not None,
            "watcher_running": watcher_running,
            "snapshots": snaps,
            "items": snaps,
        }

    def handle_backup_auto_status(request: Any) -> dict[str, Any]:
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        raw_game_dir = _single_query_value(query, "game_dir", "invalid_game_dir")
        limit = _parse_int_query(query, "limit", default=30, low=0, high=200)
        raw_save_name = _single_query_value(query, "save_name", "invalid_save_name")
        save_name: str | None = None
        if raw_save_name is not None and raw_save_name != "":
            save_name = _require_text(raw_save_name, "invalid_save_name", max_len=256)

        with lock:
            require_open()
            target_dir: Path | None = None
            if raw_game_dir is not None and raw_game_dir.strip() != "":
                target_dir = _resolve_auto_backup_game_dir(raw_game_dir)
            elif vxace_ws is not None:
                target_dir = vxace_ws.game_dir

            from .save_backup import SaveBackupError

            try:
                result = _build_auto_backup_summary_locked(
                    target_dir, limit=limit, save_name=save_name
                )
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)
        return _redact(result)

    def handle_backup_auto_config(request: Any) -> dict[str, Any]:
        nonlocal auto_backup_entries
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        allowed_keys = {"game_dir", "policy"} | _AUTO_BACKUP_POLICY_KEYS
        if body.keys() - allowed_keys:
            raise HttpJsonError(400, "unknown_field")

        has_policy_obj = "policy" in body
        flat_policy_keys = body.keys() & _AUTO_BACKUP_POLICY_KEYS
        if has_policy_obj and flat_policy_keys:
            raise HttpJsonError(400, "invalid_policy")

        if has_policy_obj:
            raw_patch = body["policy"]
            if not isinstance(raw_patch, dict):
                raise HttpJsonError(400, "invalid_policy")
            policy_patch: dict[str, Any] = dict(raw_patch)
        else:
            policy_patch = {k: body[k] for k in flat_policy_keys}

        from .save_backup import (
            SaveAutoBackupStore,
            SaveBackupError,
            SaveBackupPolicy,
            detect_save_targets,
        )

        with lock:
            require_open()
            if not auto_backup_ready_locked():
                raise HttpJsonError(503, "auto_backup_config_load_failed")

            if "game_dir" in body and body["game_dir"] is not None:
                target_dir = _resolve_auto_backup_game_dir(body["game_dir"])
            elif vxace_ws is not None:
                target_dir = vxace_ws.game_dir
            else:
                raise HttpJsonError(400, "game_dir_required")

            key = _norm_dir_key(target_dir)
            existing = auto_backup_entries.get(key) if auto_backup_entries is not None else None
            base_policy = (
                SaveBackupPolicy.from_dict(existing["policy"])
                if existing is not None
                else SaveBackupPolicy()
            )
            backup_root = compute_backup_root_locked(target_dir)

            try:
                detected = detect_save_targets(target_dir)
                if not detected.get("supported"):
                    raise HttpJsonError(400, "unsupported_game_dir")
                new_policy = SaveBackupPolicy.from_dict(policy_patch, base=base_policy)
                # 纯内存预校验 game_dir / backup_root / policy 边界，不落盘不启线程
                SaveAutoBackupStore(target_dir, backup_root, policy=new_policy)
            except HttpJsonError:
                raise
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)

            record = {
                "game_dir": str(target_dir),
                "backup_root": str(backup_root),
                "policy": new_policy.to_dict(),
                "updated_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            updated_entries = dict(auto_backup_entries or {})
            updated_entries[key] = record
            try:
                persisted = _save_auto_backup_config_file(auto_backup_config_path, updated_entries)
            except OSError:
                raise HttpJsonError(500, "auto_backup_config_persist_failed") from None
            auto_backup_entries = updated_entries

            # 仅当新策略启用或 watcher 已存在时同步更新 watcher；全关时绝不启线程
            if new_policy.enabled or backup_watcher is not None:
                watcher = get_backup_watcher_locked()
                try:
                    watcher.configure_game(target_dir, backup_root, new_policy)
                except SaveBackupError as exc:
                    raise_for_save_backup_error(exc)

            _append_audit(
                engine,
                "rpg_backup_auto_config",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(target_dir),
                    "backup_root": str(backup_root),
                    "policy": new_policy.to_dict(),
                    "persisted": persisted,
                },
            )
            summary = _build_auto_backup_summary_locked(target_dir, limit=30)
            summary["ok"] = True
            summary["persisted"] = persisted
        return _redact(summary)

    def handle_backup_auto_run(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir", "reason"}:
            raise HttpJsonError(400, "unknown_field")

        reason = "manual"
        if "reason" in body and body["reason"] is not None:
            reason = _require_text(body["reason"], "invalid_reason", max_len=32).strip()

        from .save_backup import SaveAutoBackupStore, SaveBackupError, SaveBackupPolicy

        with lock:
            require_open()
            if "game_dir" in body and body["game_dir"] is not None:
                target_dir = _resolve_auto_backup_game_dir(body["game_dir"])
            elif vxace_ws is not None:
                target_dir = vxace_ws.game_dir
            else:
                raise HttpJsonError(400, "game_dir_required")

            config_ok = auto_backup_ready_locked()
            entries_map = auto_backup_entries if config_ok and auto_backup_entries is not None else {}
            entry = entries_map.get(_norm_dir_key(target_dir))
            policy_obj = (
                SaveBackupPolicy.from_dict(entry["policy"])
                if entry is not None
                else SaveBackupPolicy()
            )
            backup_root = compute_backup_root_locked(target_dir)

            try:
                store: SaveAutoBackupStore | None = None
                if backup_watcher is not None:
                    try:
                        store = backup_watcher.get_store(target_dir)
                    except SaveBackupError:
                        store = None
                if store is not None and reason == "manual":
                    receipt = backup_watcher.run_now(target_dir, force=True)
                else:
                    active_store = store or SaveAutoBackupStore(
                        target_dir, backup_root, policy=policy_obj
                    )
                    receipt = active_store.scan_once(force=True, reason=reason)
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)

            _append_audit(
                engine,
                "rpg_backup_auto_run",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(target_dir),
                    "engine": receipt.get("engine"),
                    "reason": receipt.get("reason"),
                    "created_count": int(receipt.get("created_count", 0)),
                    "skipped_unchanged": int(receipt.get("skipped_unchanged", 0)),
                    "snapshot_ids": [
                        item.get("snapshot_id") for item in (receipt.get("created") or [])
                    ],
                },
            )
            status_after = _build_auto_backup_summary_locked(target_dir, limit=30)
            return _redact(
                {
                    "ok": True,
                    **receipt,
                    "game_dir": str(target_dir),
                    "backup_root": str(backup_root),
                    "snapshot_count": status_after["snapshot_count"],
                    "total_bytes": status_after["total_bytes"],
                    "snapshots": status_after["snapshots"],
                    "items": status_after["items"],
                    "status": status_after,
                }
            )

    def handle_backup_auto_restore(request: Any) -> dict[str, Any]:
        require_admin(request)
        body = read_json_body(request, max_bytes=8192)
        if body.keys() - {"game_dir", "snapshot_id", "dry_run", "expected_game_dir"}:
            raise HttpJsonError(400, "unknown_field")

        from .save_backup import (
            SaveAutoBackupStore,
            SaveBackupError,
            SaveBackupPolicy,
            detect_save_targets,
        )

        with lock:
            require_open()
            arm_scope = require_arm_token_valid_locked(request)
            snapshot_id = _require_text(body.get("snapshot_id"), "invalid_snapshot_id", max_len=128)
            dry_run = _require_bool(body.get("dry_run", False), "invalid_dry_run")

            if "game_dir" in body and body["game_dir"] is not None:
                target_dir = _resolve_auto_backup_game_dir(body["game_dir"])
            elif vxace_ws is not None:
                target_dir = vxace_ws.game_dir
            else:
                raise HttpJsonError(400, "game_dir_required")

            if "expected_game_dir" in body:
                expected_raw = _strip_user_path_quotes(
                    body["expected_game_dir"], "invalid_game_dir"
                )
                if _is_unc_or_device_path(expected_raw):
                    raise HttpJsonError(400, "invalid_game_dir")
                try:
                    expected_resolved: str | Path = Path(expected_raw).expanduser().resolve()
                except (OSError, ValueError):
                    expected_resolved = expected_raw
                if _norm_dir_key(expected_resolved) != _norm_dir_key(target_dir):
                    raise HttpJsonError(409, "workspace_mismatch")

            try:
                detected = detect_save_targets(
                    target_dir, include_autosave=True, include_system_save=True
                )
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)

            engine_kind = detected.get("engine")
            if engine_kind == "vxace":
                required_scope = "vxace"
            elif engine_kind in ("mv", "mz"):
                required_scope = "mvmz"
            else:
                required_scope = "all"

            if arm_scope not in ("all", required_scope):
                raise HttpJsonError(403, "arm_scope_mismatch")

            config_ok = auto_backup_ready_locked()
            entries_map = auto_backup_entries if config_ok and auto_backup_entries is not None else {}
            entry = entries_map.get(_norm_dir_key(target_dir))
            policy_obj = (
                SaveBackupPolicy.from_dict(entry["policy"])
                if entry is not None
                else SaveBackupPolicy()
            )
            backup_root = compute_backup_root_locked(target_dir)

            store: SaveAutoBackupStore | None = None
            if backup_watcher is not None:
                try:
                    store = backup_watcher.get_store(target_dir)
                except SaveBackupError:
                    store = None
            if store is None:
                store = SaveAutoBackupStore(target_dir, backup_root, policy=policy_obj)

            try:
                result = store.restore_snapshot(snapshot_id, dry_run=dry_run)
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)

            _append_audit(
                engine,
                "rpg_backup_auto_restore",
                {
                    "plugin": PLUGIN_NAME,
                    "game_dir": str(target_dir),
                    "snapshot_id": snapshot_id,
                    "dry_run": dry_run,
                    "restored": bool(result.get("restored")),
                    "engine": result.get("engine"),
                    "save_name": result.get("save_name"),
                    "target_rel_path": result.get("target_rel_path"),
                    "pre_restore_snapshot_id": result.get("pre_restore_snapshot_id"),
                    "sha256": result.get("sha256"),
                },
            )
            return _redact(
                {
                    **result,
                    "game_dir": str(target_dir),
                }
            )

    def handle_backup_auto_diff(request: Any) -> dict[str, Any]:
        with lock:
            require_open()
        query = parse_qs(urlsplit(request.path).query, keep_blank_values=True)
        raw_game_dir = _single_query_value(query, "game_dir", "invalid_game_dir")
        raw_snap_a = _single_query_value(query, "snapshot_id_a", "invalid_snapshot_id")
        if raw_snap_a is None or raw_snap_a.strip() == "":
            raise HttpJsonError(400, "invalid_snapshot_id")
        snapshot_id_a = _require_text(raw_snap_a, "invalid_snapshot_id", max_len=128)
        raw_snap_b = _single_query_value(query, "snapshot_id_b", "invalid_snapshot_id")
        snapshot_id_b: str | None = None
        if raw_snap_b is not None and raw_snap_b != "":
            snapshot_id_b = _require_text(raw_snap_b, "invalid_snapshot_id", max_len=128)
        max_changes = _parse_int_query(query, "max_changes", default=200, low=1, high=2000)

        with lock:
            require_open()
            if raw_game_dir is not None and raw_game_dir.strip() != "":
                target_dir = _resolve_auto_backup_game_dir(raw_game_dir)
            elif vxace_ws is not None:
                target_dir = vxace_ws.game_dir
            else:
                raise HttpJsonError(400, "game_dir_required")

            # 懒导入 save_backup，确保禁用插件与未使用时零导入，且严格零写盘
            from .save_backup import SaveAutoBackupStore, SaveBackupError, SaveBackupPolicy

            config_ok = auto_backup_ready_locked()
            entries_map = auto_backup_entries if config_ok and auto_backup_entries is not None else {}
            entry = entries_map.get(_norm_dir_key(target_dir))
            policy_obj = (
                SaveBackupPolicy.from_dict(entry["policy"])
                if entry is not None
                else SaveBackupPolicy()
            )
            backup_root = compute_backup_root_locked(target_dir)

            store: SaveAutoBackupStore | None = None
            if backup_watcher is not None:
                try:
                    store = backup_watcher.get_store(target_dir)
                except SaveBackupError:
                    store = None
            if store is None:
                store = SaveAutoBackupStore(target_dir, backup_root, policy=policy_obj)

            try:
                diff = store.diff_snapshots(
                    snapshot_id_a,
                    snapshot_id_b,
                    max_changes=max_changes,
                )
            except SaveBackupError as exc:
                raise_for_save_backup_error(exc)

        return _redact(
            {
                **diff,
                "game_dir": str(target_dir),
            }
        )

    routes: tuple[tuple[str, str, Callable[[Any], dict[str, Any]], bool], ...] = (
        ("GET", "/api/rpg/status", handle_status, True),
        ("POST", "/api/rpg/arm", handle_arm, False),
        ("POST", "/api/rpg/disarm", handle_disarm, False),
        ("GET", "/api/rpg/library", handle_library, True),
        ("POST", "/api/rpg/library/remove", handle_library_remove, False),
        ("POST", "/api/rpg/detect", handle_detect, True),
        ("POST", "/api/rpg/vxace/open", handle_vxace_open, True),
        ("GET", "/api/rpg/vxace/database", handle_vxace_database, True),
        ("GET", "/api/rpg/vxace/save", handle_vxace_save, True),
        ("GET", "/api/rpg/vxace/switches", handle_vxace_switches, True),
        ("GET", "/api/rpg/vxace/variables", handle_vxace_variables, True),
        ("POST", "/api/rpg/vxace/diff", handle_vxace_diff, True),
        ("POST", "/api/rpg/vxace/mutate", handle_vxace_mutate, False),
        ("POST", "/api/rpg/vxace/wash_names", handle_vxace_wash_names, False),
        ("POST", "/api/rpg/vxace/sounds", handle_vxace_sounds, False),
        ("GET", "/api/rpg/vxace/backups", handle_vxace_backups, True),
        ("POST", "/api/rpg/vxace/restore", handle_vxace_restore, False),
        ("GET", "/api/rpg/vxace/live", handle_vxace_live, True),
        ("GET", "/api/rpg/vxace/map/routes", handle_vxace_map_routes, True),
        ("GET", "/api/rpg/vxace/scout", handle_vxace_scout, True),
        ("GET", "/api/rpg/vxace/doctor", handle_vxace_doctor, True),
        ("GET", "/api/rpg/mvmz/scan", handle_mvmz_scan, True),
        ("POST", "/api/rpg/mvmz/launch", handle_mvmz_launch, False),
        ("POST", "/api/rpg/mvmz/connect", handle_mvmz_connect, True),
        ("GET", "/api/rpg/mvmz/inspect", handle_mvmz_inspect, True),
        ("POST", "/api/rpg/mvmz/mutate", handle_mvmz_mutate, False),
        ("GET", "/api/rpg/mvmz/jct", handle_mvmz_jct, True),
        ("GET", "/api/rpg/backup/auto/status", handle_backup_auto_status, True),
        ("POST", "/api/rpg/backup/auto/config", handle_backup_auto_config, False),
        ("POST", "/api/rpg/backup/auto/run", handle_backup_auto_run, False),
        ("POST", "/api/rpg/backup/auto/restore", handle_backup_auto_restore, False),
        ("GET", "/api/rpg/backup/auto/diff", handle_backup_auto_diff, True),
    )

    for method, path, handler, read_only in routes:
        workbench.register_api_route(
            method,
            path,
            handler,
            plugin_name=PLUGIN_NAME,
            read_only=read_only,
        )
    workbench.register_stop_hook(stop, plugin_name=PLUGIN_NAME)
    return True


def attach_to_engine(
    engine: Any,
    *,
    cdp_eval_factory: Callable[[str], Any] | None = None,
    process_launcher: Callable[[list[str], Path], Any] | None = None,
    vxace_live_probe_factory: Callable[..., Any] | None = None,
    vxace_process_finder: Callable[[], list[dict[str, Any]]] | None = None,
    vxace_doctor_runner: Callable[..., dict[str, Any]] | None = None,
) -> Callable[..., bool]:
    """将 ``rpg_studio`` 插件挂载到 ``engine.kernel.hooks`` 的 ``workbench.init`` 事件。"""

    def _on_workbench_init(*, workbench: Any, **_kwargs: Any) -> bool:
        return register_rpg_plugin(
            workbench,
            cdp_eval_factory=cdp_eval_factory,
            process_launcher=process_launcher,
            vxace_live_probe_factory=vxace_live_probe_factory,
            vxace_process_finder=vxace_process_finder,
            vxace_doctor_runner=vxace_doctor_runner,
        )

    engine.kernel.hooks.register("workbench.init", _on_workbench_init, plugin_name=PLUGIN_NAME)
    return _on_workbench_init


__all__ = [
    "PLUGIN_NAME",
    "UI_PLUGIN_DIR",
    "attach_to_engine",
    "register_rpg_plugin",
]
