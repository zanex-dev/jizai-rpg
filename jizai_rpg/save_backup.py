"""RPG Maker（VX Ace / MV / MZ）零注入、纯标准库存档自动守护备份与安全恢复内核。

特性与安全边界：
- 零 DLL 注入、零第三方依赖、零 `jizaihou` 依赖（纯 Python >=3.15 标准库 + 仓内 `marshal48`）；
- 统一支持 VX Ace（`Save/` 与根布局，含 `AutoSave*.rvdata2` 与可选 `SystemSave*.rvdata2`）、
  MV（`www/save/` 与 `save/`）与 MZ（`save/`，含 `file0.rmmzsave` 自动存档与可选 `config`/`global`）；
- 默认关闭（`enabled=False`）：初始化、状态查询与未启用轮询严格零写盘、零后台线程；
- 纯 `os.stat` 极轻轮询 + SHA-256 内容去重（无变化 0 写盘）+ 滚动配额裁剪（份数 + MB）；
- 严禁往游戏目录内或 `_versions/` 写入自动快照（避免破坏 `VxAceWorkspace` 3/4 段契约）；
- 全链路拒绝 UNC/设备路径与 symlink/junction，恢复前校验 `manifest.json` + SHA-256 +
  目标 `is_relative_to(game_dir)` 归属 + VX Ace Marshal 4.8 完整性 + 自动留 `pre_restore` 快照 +
  `os.replace` 原子写盘。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any

from .marshal48 import MarshalError, parse_all_chunks


class SaveBackupError(ValueError):
    """RPG 存档自动备份的参数、安全边界、布局探测与快照完整性错误。"""

    def __init__(self, message: str, *, code: str = "save_backup_error") -> None:
        super().__init__(message)
        self.code = code


_POLICY_FIELDS: frozenset[str] = frozenset(
    {
        "enabled",
        "interval_sec",
        "max_snapshots",
        "max_total_mb",
        "include_autosave",
        "include_system_save",
    }
)

_INTERVAL_MIN_SEC: float = 1.0
_INTERVAL_MAX_SEC: float = 300.0
_MAX_SNAPSHOTS_MIN: int = 1
_MAX_SNAPSHOTS_MAX: int = 200
_MAX_TOTAL_MB_MIN: int = 8
_MAX_TOTAL_MB_MAX: int = 2048
_MAX_SAVE_FILE_BYTES: int = 64 * 1024 * 1024
_SNAPSHOT_SCHEMA_VERSION: int = 1

_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

_ENGINE_EXTENSIONS: dict[str, str] = {
    "vxace": ".rvdata2",
    "mv": ".rpgsave",
    "mz": ".rmmzsave",
}

_VXACE_DB_EXCLUSIONS: frozenset[str] = frozenset(
    {
        "actors.rvdata2",
        "animations.rvdata2",
        "armors.rvdata2",
        "classes.rvdata2",
        "commonevents.rvdata2",
        "dataex.rvdata2",
        "enemies.rvdata2",
        "items.rvdata2",
        "mapinfos.rvdata2",
        "skills.rvdata2",
        "states.rvdata2",
        "tilesets.rvdata2",
        "troops.rvdata2",
        "weapons.rvdata2",
    }
)
_VXACE_SYSTEM_SAVES: frozenset[str] = frozenset(
    {"config.rvdata2", "global.rvdata2", "system.rvdata2"}
)
_MZ_SYSTEM_SAVES: frozenset[str] = frozenset({"config.rmmzsave", "global.rmmzsave"})
_MV_SYSTEM_SAVES: frozenset[str] = frozenset({"config.rpgsave", "global.rpgsave"})


# ---------------------------------------------------------------------------
# 严格类型、路径与文件系统安全校验工具
# ---------------------------------------------------------------------------


def _is_bool_strict(value: Any) -> bool:
    return type(value) is bool


def _is_int_strict(value: Any) -> bool:
    return type(value) is int


def _is_real_number_strict(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _is_unc_or_device_path(text: str) -> bool:
    """拦截 Windows UNC 网络路径与设备命名空间前缀，杜绝 SMB 外连与设备访问。"""
    if len(text) >= 2 and text[0] in ("\\", "/") and text[1] in ("\\", "/"):
        return True
    norm = text.replace("/", "\\").lower()
    return (
        norm.startswith("\\\\")
        or norm.startswith("\\\\?\\")
        or norm.startswith("\\\\?\\unc\\")
        or norm.startswith("\\\\.\\")
    )


def _is_link_or_junction(path: Path) -> bool:
    """判断路径是否为符号链接或 Windows NTFS 目录联接（Junction）。"""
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


def _norm_dir_key(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _validate_local_path_text(raw_path: Any, *, field: str) -> str:
    """校验本地路径参数，拒绝非字符串/PathLike、控制字符与 UNC/设备路径。"""
    if isinstance(raw_path, str):
        text = raw_path
    elif isinstance(raw_path, os.PathLike):
        fspath = os.fspath(raw_path)
        if not isinstance(fspath, str):
            raise SaveBackupError(
                f"{field} must be a str or str-PathLike, got {type(raw_path).__name__}",
                code="invalid_path",
            )
        text = fspath
    else:
        raise SaveBackupError(
            f"{field} must be a Path or str, got {type(raw_path).__name__}",
            code="invalid_path",
        )

    text = text.strip()
    if not text:
        raise SaveBackupError(f"{field} must be a non-empty path", code="invalid_path")
    if "\x00" in text or any(ord(ch) < 32 for ch in text):
        raise SaveBackupError(
            f"{field} contains illegal control characters: {text!r}",
            code="invalid_path",
        )
    if _is_unc_or_device_path(text):
        raise SaveBackupError(
            f"{field} must not be a UNC or device path: {text!r}",
            code="unsafe_path",
        )
    return text


def _assert_no_link_on_existing_tail(raw_path: Path, *, field: str) -> None:
    """检查目标路径及其已存在末尾组件与直接父目录，拒绝 symlink/junction。"""
    cur = raw_path
    while True:
        try:
            exists_link = os.path.lexists(cur)
        except OSError as exc:
            raise SaveBackupError(f"Cannot inspect {field}: {exc}", code="invalid_path") from None
        if exists_link:
            if _is_link_or_junction(cur):
                raise SaveBackupError(
                    f"{field} must not be a symlink or junction: {cur}",
                    code="symlink_not_allowed",
                )
            parent = cur.parent
            if parent != cur:
                try:
                    if os.path.lexists(parent) and _is_link_or_junction(parent):
                        raise SaveBackupError(
                            f"{field} parent must not be a symlink or junction: {parent}",
                            code="symlink_not_allowed",
                        )
                except SaveBackupError:
                    raise
                except OSError as exc:
                    raise SaveBackupError(
                        f"Cannot inspect {field} parent: {exc}",
                        code="invalid_path",
                    ) from None
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent


def _assert_no_link_in_rel_chain(base_dir: Path, target_path: Path, *, field: str) -> None:
    """从 `base_dir` 逐级向下检查至 `target_path`，凡已存在段均严禁 symlink/junction。"""
    try:
        rel_parts = target_path.relative_to(base_dir).parts
    except ValueError:
        raise SaveBackupError(
            f"{field} escapes base directory: {target_path}",
            code="path_escape",
        ) from None
    cur = base_dir
    for part in rel_parts:
        cur = cur / part
        try:
            exists_link = os.path.lexists(cur)
        except OSError as exc:
            raise SaveBackupError(f"Cannot inspect {field}: {exc}", code="invalid_path") from None
        if exists_link and _is_link_or_junction(cur):
            raise SaveBackupError(
                f"{field} must not traverse symlink or junction: {cur}",
                code="symlink_not_allowed",
            )


def _resolve_safe_existing_dir(raw_path: Path | str, *, field: str = "game_dir") -> Path:
    """严格解析已存在的本地真实目录（禁止 UNC/设备路径、symlink/junction）。"""
    text = _validate_local_path_text(raw_path, field=field)
    try:
        expanded = Path(text).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SaveBackupError(f"Invalid {field}: {exc}", code="invalid_path") from None
    if _is_unc_or_device_path(str(expanded)):
        raise SaveBackupError(
            f"{field} expanded to UNC or device path: {expanded!r}",
            code="unsafe_path",
        )

    try:
        exists_link = os.path.lexists(expanded)
    except OSError as exc:
        raise SaveBackupError(f"Cannot inspect {field}: {exc}", code="invalid_path") from None
    if not exists_link:
        raise SaveBackupError(f"{field} not found: {expanded}", code="game_dir_not_found")
    if _is_link_or_junction(expanded):
        raise SaveBackupError(
            f"{field} must not be a symlink or junction: {expanded}",
            code="symlink_not_allowed",
        )

    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise SaveBackupError(f"Failed to resolve {field}: {exc}", code="invalid_path") from None

    if _is_unc_or_device_path(str(resolved)):
        raise SaveBackupError(
            f"{field} resolved to UNC or device path: {resolved!r}",
            code="unsafe_path",
        )
    if _is_link_or_junction(resolved):
        raise SaveBackupError(
            f"{field} must not be a symlink or junction: {resolved}",
            code="symlink_not_allowed",
        )
    if not resolved.is_dir():
        raise SaveBackupError(f"{field} is not a directory: {resolved}", code="invalid_path")
    return resolved


def _resolve_safe_backup_root(raw_path: Path | str, game_dir: Path) -> Path:
    """严格校验自动备份根目录（不自动创建目录，且严禁落入游戏目录或包含游戏目录）。"""
    text = _validate_local_path_text(raw_path, field="backup_root")
    try:
        expanded = Path(text).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SaveBackupError(f"Invalid backup_root: {exc}", code="invalid_backup_root") from None
    if _is_unc_or_device_path(str(expanded)):
        raise SaveBackupError(
            f"backup_root expanded to UNC or device path: {expanded!r}",
            code="unsafe_path",
        )

    _assert_no_link_on_existing_tail(expanded, field="backup_root")
    try:
        if os.path.lexists(expanded) and not expanded.is_dir():
            raise SaveBackupError(
                f"backup_root exists and is not a directory: {expanded}",
                code="invalid_backup_root",
            )
        resolved = expanded.resolve(strict=False)
    except SaveBackupError:
        raise
    except OSError as exc:
        raise SaveBackupError(
            f"Failed to resolve backup_root: {exc}",
            code="invalid_backup_root",
        ) from None

    if _is_unc_or_device_path(str(resolved)):
        raise SaveBackupError(
            f"backup_root resolved to UNC or device path: {resolved!r}",
            code="unsafe_path",
        )
    if resolved.is_relative_to(game_dir) or game_dir.is_relative_to(resolved):
        raise SaveBackupError(
            "backup_root must be outside game_dir (never inside game_dir or _versions/)",
            code="invalid_backup_root",
        )
    return resolved


def _validate_single_save_name(
    name: Any,
    *,
    expected_ext: str | None = None,
    field: str = "save_name",
) -> str:
    """严格校验单段存档文件名，阻断路径穿越、控制字符与非法扩展名。"""
    if not isinstance(name, str) or not name:
        raise SaveBackupError(f"{field} must be a non-empty string", code="invalid_save_name")
    if name.strip() != name:
        raise SaveBackupError(
            f"{field} must not have leading or trailing whitespace: {name!r}",
            code="invalid_save_name",
        )
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise SaveBackupError(
            f"{field} contains illegal control characters: {name!r}",
            code="invalid_save_name",
        )
    if "/" in name or "\\" in name or ":" in name:
        raise SaveBackupError(
            f"{field} must be a single filename without path separators: {name!r}",
            code="invalid_save_name",
        )
    if ".." in name or name.startswith(".") or name.endswith("."):
        raise SaveBackupError(
            f"{field} contains forbidden dot sequence: {name!r}",
            code="invalid_save_name",
        )
    if Path(name).name != name:
        raise SaveBackupError(f"{field} must be a bare filename: {name!r}", code="invalid_save_name")
    stem = Path(name).stem.lower()
    if stem in _WINDOWS_RESERVED_STEMS:
        raise SaveBackupError(
            f"{field} uses a reserved device name: {name!r}",
            code="invalid_save_name",
        )
    if expected_ext is not None:
        ext_low = expected_ext.lower()
        if not name.lower().endswith(ext_low) or len(name) <= len(ext_low):
            raise SaveBackupError(
                f"{field} must end with {ext_low!r}: {name!r}",
                code="invalid_save_name",
            )
    return name


def _validate_snapshot_id(snapshot_id: Any) -> str:
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise SaveBackupError("snapshot_id must be a non-empty string", code="invalid_snapshot_id")
    if snapshot_id.strip() != snapshot_id or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise SaveBackupError(
            f"snapshot_id contains illegal characters or format: {snapshot_id!r}",
            code="invalid_snapshot_id",
        )
    if Path(snapshot_id).name != snapshot_id:
        raise SaveBackupError(
            f"snapshot_id must be a single segment: {snapshot_id!r}",
            code="invalid_snapshot_id",
        )
    return snapshot_id


def _sanitize_reason(reason: Any) -> str:
    if not isinstance(reason, str):
        raise SaveBackupError(
            f"reason must be a string, got {type(reason).__name__}",
            code="invalid_argument",
        )
    cleaned = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in ("_", "-"))) else "_" for ch in reason.strip())
    cleaned = cleaned.strip("_-")[:24]
    return cleaned or "watch"


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """同目录临时文件落盘 + `fsync` + `os.replace` 原子替换。"""
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.lexists(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _safe_remove_snapshot_dir(snap_dir: Path, expected_parent: Path) -> None:
    """单层安全删除快照目录（严禁跟随 symlink/junction，校验父目录归属）。"""
    if _is_link_or_junction(snap_dir):
        raise SaveBackupError(
            f"Refusing to remove symlinked snapshot directory: {snap_dir}",
            code="symlink_not_allowed",
        )
    resolved_parent = expected_parent.resolve()
    resolved_dir = snap_dir.resolve()
    if resolved_dir.parent != resolved_parent or not resolved_dir.is_relative_to(resolved_parent):
        raise SaveBackupError(
            f"Refusing to remove directory outside snapshots root: {snap_dir}",
            code="path_escape",
        )
    for entry in list(resolved_dir.iterdir()):
        if _is_link_or_junction(entry):
            entry.unlink()
            continue
        if entry.is_file():
            entry.unlink()
        elif entry.is_dir():
            raise SaveBackupError(
                f"Unexpected nested subdirectory inside snapshot: {entry}",
                code="corrupt_snapshot",
            )
    resolved_dir.rmdir()


def _is_real_dir_under(base_dir: Path, directory: Path) -> bool:
    """判断路径为 `base_dir` 内非软链/非联接的真实目录；若路径为软链则直接抛错。"""
    _assert_no_link_in_rel_chain(base_dir, directory, field=directory.name or "dir")
    if not directory.exists():
        return False
    if not directory.is_dir():
        return False
    try:
        resolved = directory.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_relative_to(base_dir)


def _is_real_file_under(base_dir: Path, file_path: Path) -> bool:
    """判断路径为 `base_dir` 内非软链/非联接的真实常规文件；路径段含软链则直接抛错。"""
    _assert_no_link_in_rel_chain(base_dir, file_path, field=file_path.name or "file")
    if not file_path.exists():
        return False
    try:
        st = file_path.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    try:
        resolved = file_path.resolve(strict=True)
    except OSError:
        return False
    return resolved.is_relative_to(base_dir)


def _dir_has_real_suffix_file(base_dir: Path, directory: Path, suffix: str) -> bool:
    if not _is_real_dir_under(base_dir, directory):
        return False
    ext = suffix.lower()
    try:
        for entry in directory.iterdir():
            if _is_link_or_junction(entry):
                continue
            if not entry.name.lower().endswith(ext):
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                return True
    except OSError:
        return False
    return False


# ---------------------------------------------------------------------------
# 策略数据模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SaveBackupPolicy:
    """单游戏存档自动备份策略（不可变、全字段严格类型与范围校验）。"""

    enabled: bool = False
    interval_sec: float = 5.0
    max_snapshots: int = 20
    max_total_mb: int = 128
    include_autosave: bool = True
    include_system_save: bool = False

    def __post_init__(self) -> None:
        if not _is_bool_strict(self.enabled):
            raise SaveBackupError(
                f"enabled must be a bool, got {type(self.enabled).__name__}",
                code="invalid_policy",
            )
        if not _is_real_number_strict(self.interval_sec):
            raise SaveBackupError(
                f"interval_sec must be a finite int or float (not bool), got {self.interval_sec!r}",
                code="invalid_policy",
            )
        interval_val = float(self.interval_sec)
        if not (_INTERVAL_MIN_SEC <= interval_val <= _INTERVAL_MAX_SEC):
            raise SaveBackupError(
                f"interval_sec must be within [{_INTERVAL_MIN_SEC}, {_INTERVAL_MAX_SEC}], got {interval_val}",
                code="invalid_policy",
            )
        object.__setattr__(self, "interval_sec", interval_val)

        if not _is_int_strict(self.max_snapshots):
            raise SaveBackupError(
                f"max_snapshots must be an int (not bool), got {self.max_snapshots!r}",
                code="invalid_policy",
            )
        if not (_MAX_SNAPSHOTS_MIN <= self.max_snapshots <= _MAX_SNAPSHOTS_MAX):
            raise SaveBackupError(
                f"max_snapshots must be within [{_MAX_SNAPSHOTS_MIN}, {_MAX_SNAPSHOTS_MAX}], got {self.max_snapshots}",
                code="invalid_policy",
            )

        if not _is_int_strict(self.max_total_mb):
            raise SaveBackupError(
                f"max_total_mb must be an int (not bool), got {self.max_total_mb!r}",
                code="invalid_policy",
            )
        if not (_MAX_TOTAL_MB_MIN <= self.max_total_mb <= _MAX_TOTAL_MB_MAX):
            raise SaveBackupError(
                f"max_total_mb must be within [{_MAX_TOTAL_MB_MIN}, {_MAX_TOTAL_MB_MAX}], got {self.max_total_mb}",
                code="invalid_policy",
            )

        if not _is_bool_strict(self.include_autosave):
            raise SaveBackupError(
                f"include_autosave must be a bool, got {type(self.include_autosave).__name__}",
                code="invalid_policy",
            )
        if not _is_bool_strict(self.include_system_save):
            raise SaveBackupError(
                f"include_system_save must be a bool, got {type(self.include_system_save).__name__}",
                code="invalid_policy",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval_sec": self.interval_sec,
            "max_snapshots": self.max_snapshots,
            "max_total_mb": self.max_total_mb,
            "include_autosave": self.include_autosave,
            "include_system_save": self.include_system_save,
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any] | None,
        *,
        base: SaveBackupPolicy | None = None,
    ) -> SaveBackupPolicy:
        defaults = base if base is not None else cls()
        if data is None:
            return defaults
        if not isinstance(data, Mapping):
            raise SaveBackupError(
                f"policy must be a mapping, got {type(data).__name__}",
                code="invalid_policy",
            )
        unknown = sorted(k for k in data.keys() if k not in _POLICY_FIELDS)
        if unknown:
            raise SaveBackupError(
                f"Unknown policy fields: {unknown}",
                code="invalid_policy",
            )
        merged = defaults.to_dict()
        merged.update(data)
        return cls(**merged)


def _coerce_policy(
    policy: SaveBackupPolicy | Mapping[str, Any] | None,
    *,
    base: SaveBackupPolicy | None = None,
) -> SaveBackupPolicy:
    if policy is None:
        return base if base is not None else SaveBackupPolicy()
    if isinstance(policy, SaveBackupPolicy):
        return policy
    if isinstance(policy, Mapping):
        return SaveBackupPolicy.from_dict(policy, base=base)
    raise SaveBackupError(
        f"policy must be SaveBackupPolicy, mapping, or None, got {type(policy).__name__}",
        code="invalid_policy",
    )


# ---------------------------------------------------------------------------
# 引擎与存档布局探测
# ---------------------------------------------------------------------------


def _classify_save_kind(engine: str, filename: str, *, save_in_root: bool) -> str | None:
    """根据引擎类型与文件名分类为 `save` / `autosave` / `system_save`，无关文件返回 `None`。"""
    low = filename.lower()
    if engine == "vxace":
        if not low.endswith(".rvdata2"):
            return None
        if low in _VXACE_DB_EXCLUSIONS:
            return None
        if low.startswith("autosave"):
            return "autosave"
        if low.startswith("systemsave") or low in _VXACE_SYSTEM_SAVES:
            return "system_save"
        if save_in_root:
            # 根布局下排除明显非存档文件（数据库已被上面拦截），其余单段 .rvdata2 均为存档候选
            return "save"
        return "save"
    if engine == "mz":
        if not low.endswith(".rmmzsave"):
            return None
        if low in _MZ_SYSTEM_SAVES:
            return "system_save"
        if low == "file0.rmmzsave" or low.startswith("autosave"):
            return "autosave"
        return "save"
    if engine == "mv":
        if not low.endswith(".rpgsave"):
            return None
        if low in _MV_SYSTEM_SAVES:
            return "system_save"
        if low == "file0.rpgsave" or low.startswith("autosave"):
            return "autosave"
        return "save"
    return None


def _detect_engine_and_save_dir(resolved_game_dir: Path) -> tuple[str, Path | None, bool]:
    """探测 `vxace | mz | mv | unknown` 及其存档目录与 `save_in_root` 标记。"""
    # 1. VX Ace（解包 Data/System.rvdata2）
    if _is_real_dir_under(resolved_game_dir, resolved_game_dir / "Data") and _is_real_file_under(
        resolved_game_dir, resolved_game_dir / "Data" / "System.rvdata2"
    ):
        return _resolve_vxace_save_dir(resolved_game_dir)

    # 2. RPG Maker MZ（data/System.json + js/rmmz_core.js|rmmz_managers.js）
    if _is_real_file_under(resolved_game_dir, resolved_game_dir / "data" / "System.json") and (
        _is_real_file_under(resolved_game_dir, resolved_game_dir / "js" / "rmmz_core.js")
        or _is_real_file_under(resolved_game_dir, resolved_game_dir / "js" / "rmmz_managers.js")
    ):
        mz_save_dir = resolved_game_dir / "save"
        _assert_no_link_in_rel_chain(resolved_game_dir, mz_save_dir, field="save_dir")
        return "mz", mz_save_dir, False

    # 3. RPG Maker MV（标准 www/ 包装布局）
    if _is_real_file_under(resolved_game_dir, resolved_game_dir / "www" / "data" / "System.json"):
        www_save = resolved_game_dir / "www" / "save"
        root_save = resolved_game_dir / "save"
        _assert_no_link_in_rel_chain(resolved_game_dir, www_save, field="save_dir")
        _assert_no_link_in_rel_chain(resolved_game_dir, root_save, field="save_dir")
        if _is_real_dir_under(resolved_game_dir, www_save):
            return "mv", www_save, False
        if _is_real_dir_under(resolved_game_dir, root_save):
            return "mv", root_save, False
        return "mv", www_save, False

    # 4. RPG Maker MV（扁平根目录布局：data/System.json + js/rpg_core.js）
    if _is_real_file_under(
        resolved_game_dir, resolved_game_dir / "data" / "System.json"
    ) and _is_real_file_under(resolved_game_dir, resolved_game_dir / "js" / "rpg_core.js"):
        mv_save_dir = resolved_game_dir / "save"
        _assert_no_link_in_rel_chain(resolved_game_dir, mv_save_dir, field="save_dir")
        return "mv", mv_save_dir, False

    # 5. VX Ace（未解包加密包 *.rgss3a）
    if _dir_has_real_suffix_file(resolved_game_dir, resolved_game_dir, ".rgss3a"):
        return _resolve_vxace_save_dir(resolved_game_dir)

    return "unknown", None, False


def _resolve_vxace_save_dir(resolved_game_dir: Path) -> tuple[str, Path, bool]:
    """按 `VxAceWorkspace` 同口径检测 VX Ace 的 `Save/` vs 根布局。"""
    default_save_dir = resolved_game_dir / "Save"
    _assert_no_link_in_rel_chain(resolved_game_dir, default_save_dir, field="save_dir")
    if _dir_has_real_suffix_file(resolved_game_dir, default_save_dir, ".rvdata2"):
        return "vxace", default_save_dir, False
    if _dir_has_real_suffix_file(resolved_game_dir, resolved_game_dir, ".rvdata2"):
        return "vxace", resolved_game_dir, True
    if not _is_real_dir_under(
        resolved_game_dir, default_save_dir / "_versions"
    ) and _is_real_dir_under(resolved_game_dir, resolved_game_dir / "_versions"):
        return "vxace", resolved_game_dir, True
    return "vxace", default_save_dir, False


def detect_save_targets(
    game_dir: Path | str,
    *,
    include_autosave: bool = True,
    include_system_save: bool = False,
) -> dict[str, Any]:
    """安全探测 RPG Maker（VX Ace / MV / MZ）游戏目录布局与候选存档清单（纯只读、零写盘）。

    - 拒绝 UNC/设备路径与 symlink/junction（目标目录或关键子目录为软链/联接时直接报错）；
    - 存档目录内单个软链文件不会被读取或跟随，统一跳过并记录于 `skipped_symlinks`。
    """
    if not _is_bool_strict(include_autosave):
        raise SaveBackupError(
            f"include_autosave must be a bool, got {type(include_autosave).__name__}",
            code="invalid_argument",
        )
    if not _is_bool_strict(include_system_save):
        raise SaveBackupError(
            f"include_system_save must be a bool, got {type(include_system_save).__name__}",
            code="invalid_argument",
        )

    resolved_game_dir = _resolve_safe_existing_dir(game_dir, field="game_dir")
    engine, save_dir, save_in_root = _detect_engine_and_save_dir(resolved_game_dir)
    save_ext = _ENGINE_EXTENSIONS.get(engine)

    saves: list[dict[str, Any]] = []
    skipped_symlinks: list[str] = []
    save_dir_exists = False

    if save_dir is not None and save_ext is not None:
        _assert_no_link_in_rel_chain(resolved_game_dir, save_dir, field="save_dir")
        if save_dir.exists():
            if not save_dir.is_dir():
                raise SaveBackupError(
                    f"save_dir exists and is not a directory: {save_dir}",
                    code="invalid_save_dir",
                )
            resolved_save_dir = save_dir.resolve(strict=True)
            if not resolved_save_dir.is_relative_to(resolved_game_dir):
                raise SaveBackupError(
                    f"save_dir escapes game_dir: {save_dir}",
                    code="path_escape",
                )
            save_dir_exists = True
            try:
                entries = sorted(resolved_save_dir.iterdir(), key=lambda p: p.name.lower())
            except OSError as exc:
                raise SaveBackupError(
                    f"Failed to scan save directory: {exc}",
                    code="scan_failed",
                ) from None

            for entry in entries:
                if _is_link_or_junction(entry):
                    if entry.name.lower().endswith(save_ext):
                        skipped_symlinks.append(entry.name)
                    continue
                try:
                    clean_name = _validate_single_save_name(entry.name, expected_ext=save_ext)
                except SaveBackupError:
                    continue
                kind = _classify_save_kind(engine, clean_name, save_in_root=save_in_root)
                if kind is None:
                    continue
                if kind == "autosave" and not include_autosave:
                    continue
                if kind == "system_save" and not include_system_save:
                    continue
                try:
                    st = entry.lstat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                try:
                    resolved_entry = entry.resolve(strict=True)
                except OSError:
                    continue
                if (
                    resolved_entry.parent != resolved_save_dir
                    or not resolved_entry.is_relative_to(resolved_game_dir)
                ):
                    continue
                rel_path = resolved_entry.relative_to(resolved_game_dir).as_posix()
                saves.append(
                    {
                        "name": clean_name,
                        "kind": kind,
                        "rel_path": rel_path,
                        "path": str(resolved_entry),
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "mtime_ns": st.st_mtime_ns,
                        "ctime_ns": st.st_ctime_ns,
                        "ino": st.st_ino,
                    }
                )

    return {
        "game_dir": str(resolved_game_dir),
        "engine": engine,
        "supported": engine in _ENGINE_EXTENSIONS,
        "save_dir": str(save_dir) if save_dir is not None else None,
        "save_dir_exists": save_dir_exists,
        "save_in_root": save_in_root,
        "save_extension": save_ext,
        "save_count": len(saves),
        "saves": saves,
        "skipped_symlinks": skipped_symlinks,
    }


# ---------------------------------------------------------------------------
# 单游戏自动备份存储引擎
# ---------------------------------------------------------------------------


class SaveAutoBackupStore:
    """单游戏外部存档自动快照存储（SHA-256 去重、配额滚动裁剪、安全恢复）。"""

    def __init__(
        self,
        game_dir: Path | str,
        backup_root: Path | str,
        *,
        policy: SaveBackupPolicy | Mapping[str, Any] | None = None,
    ) -> None:
        self.game_dir: Path = _resolve_safe_existing_dir(game_dir, field="game_dir")
        self.backup_root: Path = _resolve_safe_backup_root(backup_root, self.game_dir)
        self._policy: SaveBackupPolicy = _coerce_policy(policy)
        self._lock = threading.RLock()

        # 纯 os.stat 极轻缓存：save_name_cf -> (size, mtime_ns, ctime_ns, ino, sha256)
        self._stat_cache: dict[str, tuple[int, int, int, int, str]] = {}
        # 已知最近已备份/已恢复内容摘要：save_name_cf -> sha256
        self._latest_sha256: dict[str, str] = {}
        self._baseline_loaded: bool = False

        self._last_scan_at: str | None = None
        self._last_backup_at: str | None = None
        self._last_error: str | None = None
        self._scan_runs: int = 0

    @property
    def policy(self) -> SaveBackupPolicy:
        with self._lock:
            return self._policy

    def update_policy(self, policy: SaveBackupPolicy | Mapping[str, Any]) -> SaveBackupPolicy:
        with self._lock:
            new_policy = _coerce_policy(policy, base=self._policy)
            self._policy = new_policy
            return new_policy

    @property
    def _snapshots_dir(self) -> Path:
        return self.backup_root / "snapshots"

    def _assert_backup_tree_safe(self) -> None:
        """校验 `backup_root` 及其 `snapshots/` 目录非 symlink/junction。"""
        _assert_no_link_on_existing_tail(self.backup_root, field="backup_root")
        if os.path.lexists(self.backup_root) and not self.backup_root.is_dir():
            raise SaveBackupError(
                f"backup_root exists and is not a directory: {self.backup_root}",
                code="invalid_backup_root",
            )
        snaps = self._snapshots_dir
        if os.path.lexists(snaps):
            if _is_link_or_junction(snaps):
                raise SaveBackupError(
                    f"snapshots directory must not be a symlink or junction: {snaps}",
                    code="symlink_not_allowed",
                )
            if not snaps.is_dir():
                raise SaveBackupError(
                    f"snapshots path is not a directory: {snaps}",
                    code="corrupt_backup_root",
                )
            if not snaps.resolve(strict=True).is_relative_to(self.backup_root):
                raise SaveBackupError(
                    f"snapshots directory escapes backup_root: {snaps}",
                    code="path_escape",
                )

    def _parse_manifest(
        self,
        snap_dir: Path,
        *,
        strict: bool,
    ) -> dict[str, Any] | None:
        """读取并校验单份快照的 `manifest.json` 及对应载荷路径（纯只读）。"""
        snap_name = snap_dir.name
        try:
            clean_id = _validate_snapshot_id(snap_name)
        except SaveBackupError:
            if strict:
                raise
            return None

        if _is_link_or_junction(snap_dir) or not snap_dir.is_dir():
            if strict:
                raise SaveBackupError(
                    f"Snapshot directory is missing or symlinked: {clean_id}",
                    code="symlink_not_allowed" if _is_link_or_junction(snap_dir) else "snapshot_not_found",
                )
            return None

        resolved_snaps = self._snapshots_dir.resolve(strict=True)
        resolved_snap = snap_dir.resolve(strict=True)
        if resolved_snap.parent != resolved_snaps or not resolved_snap.is_relative_to(self.backup_root):
            if strict:
                raise SaveBackupError(
                    f"Snapshot directory escapes backup_root: {clean_id}",
                    code="path_escape",
                )
            return None

        manifest_path = resolved_snap / "manifest.json"
        if not os.path.lexists(manifest_path):
            if strict:
                raise SaveBackupError(
                    f"Snapshot manifest missing: {clean_id}",
                    code="corrupt_snapshot",
                )
            return None
        if _is_link_or_junction(manifest_path):
            if strict:
                raise SaveBackupError(
                    f"Snapshot manifest must not be a symlink: {clean_id}",
                    code="symlink_not_allowed",
                )
            return None

        try:
            st_manifest = manifest_path.lstat()
            if not stat.S_ISREG(st_manifest.st_mode):
                raise SaveBackupError(
                    f"Snapshot manifest is not a regular file: {clean_id}",
                    code="corrupt_snapshot",
                )
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except SaveBackupError:
            if strict:
                raise
            return None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            if strict:
                raise SaveBackupError(
                    f"Corrupt snapshot manifest in {clean_id}: {exc}",
                    code="corrupt_snapshot",
                ) from None
            return None

        if not isinstance(data, dict):
            if strict:
                raise SaveBackupError(
                    f"Snapshot manifest must be a JSON object: {clean_id}",
                    code="corrupt_snapshot",
                )
            return None

        try:
            schema_ver = data.get("schema_version")
            if not _is_int_strict(schema_ver) or schema_ver != _SNAPSHOT_SCHEMA_VERSION:
                raise SaveBackupError(
                    f"Unsupported snapshot schema_version: {schema_ver!r}",
                    code="corrupt_snapshot",
                )
            if data.get("snapshot_id") != clean_id:
                raise SaveBackupError(
                    f"Manifest snapshot_id mismatch for {clean_id}",
                    code="corrupt_snapshot",
                )
            engine = data.get("engine")
            if engine not in _ENGINE_EXTENSIONS:
                raise SaveBackupError(
                    f"Unsupported engine in snapshot manifest: {engine!r}",
                    code="corrupt_snapshot",
                )
            save_in_root = data.get("save_in_root")
            if not _is_bool_strict(save_in_root):
                raise SaveBackupError(
                    f"Invalid save_in_root in manifest: {save_in_root!r}",
                    code="corrupt_snapshot",
                )
            save_name = _validate_single_save_name(
                data.get("save_name"),
                expected_ext=_ENGINE_EXTENSIONS[engine],
                field="manifest.save_name",
            )
            created_ns = data.get("created_ns")
            if not _is_int_strict(created_ns) or created_ns <= 0:
                raise SaveBackupError(
                    f"Invalid created_ns in manifest: {created_ns!r}",
                    code="corrupt_snapshot",
                )
            size = data.get("size")
            if not _is_int_strict(size) or size < 0:
                raise SaveBackupError(
                    f"Invalid size in manifest: {size!r}",
                    code="corrupt_snapshot",
                )
            sha256_hex = data.get("sha256")
            if not isinstance(sha256_hex, str) or not _SHA256_RE.fullmatch(sha256_hex):
                raise SaveBackupError(
                    f"Invalid sha256 in manifest: {sha256_hex!r}",
                    code="corrupt_snapshot",
                )
            source_rel_path = data.get("source_rel_path")
            if not isinstance(source_rel_path, str) or not source_rel_path:
                raise SaveBackupError(
                    f"Invalid source_rel_path in manifest: {source_rel_path!r}",
                    code="corrupt_snapshot",
                )
            if (
                "\x00" in source_rel_path
                or ":" in source_rel_path
                or source_rel_path.startswith(("/", "\\"))
                or ".." in source_rel_path.replace("\\", "/").split("/")
            ):
                raise SaveBackupError(
                    f"Unsafe source_rel_path in manifest: {source_rel_path!r}",
                    code="corrupt_snapshot",
                )
            payload_path = resolved_snap / save_name
            if not os.path.lexists(payload_path):
                raise SaveBackupError(
                    f"Snapshot payload missing: {clean_id}/{save_name}",
                    code="corrupt_snapshot",
                )
            if _is_link_or_junction(payload_path):
                raise SaveBackupError(
                    f"Snapshot payload must not be a symlink: {clean_id}/{save_name}",
                    code="symlink_not_allowed",
                )
            st_payload = payload_path.lstat()
            if not stat.S_ISREG(st_payload.st_mode):
                raise SaveBackupError(
                    f"Snapshot payload is not a regular file: {clean_id}/{save_name}",
                    code="corrupt_snapshot",
                )
            resolved_payload = payload_path.resolve(strict=True)
            if resolved_payload.parent != resolved_snap or not resolved_payload.is_relative_to(self.backup_root):
                raise SaveBackupError(
                    f"Snapshot payload escapes snapshot directory: {clean_id}/{save_name}",
                    code="path_escape",
                )
        except SaveBackupError:
            if strict:
                raise
            return None
        except OSError as exc:
            if strict:
                raise SaveBackupError(
                    f"Cannot inspect snapshot payload {clean_id}: {exc}",
                    code="corrupt_snapshot",
                ) from None
            return None

        created_at = data.get("created_at")
        if not isinstance(created_at, str) or not created_at:
            created_at = datetime.fromtimestamp(created_ns / 10**9, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        reason = data.get("reason") if isinstance(data.get("reason"), str) else "watch"
        save_kind = data.get("save_kind") if isinstance(data.get("save_kind"), str) else "save"

        return {
            "snapshot_id": clean_id,
            "created_ns": created_ns,
            "created_at": created_at,
            "reason": reason,
            "engine": engine,
            "save_in_root": save_in_root,
            "save_name": save_name,
            "save_kind": save_kind,
            "source_rel_path": source_rel_path.replace("\\", "/"),
            "size": size,
            "sha256": sha256_hex,
            "disk_bytes": st_payload.st_size + st_manifest.st_size,
            "payload_path": str(resolved_payload),
        }

    def _scan_all_snapshots_locked(self) -> list[dict[str, Any]]:
        """扫描全部有效快照并按 `(created_ns, snapshot_id)` 倒序返回（纯只读）。"""
        self._assert_backup_tree_safe()
        snaps_dir = self._snapshots_dir
        if not snaps_dir.exists():
            return []
        items: list[dict[str, Any]] = []
        try:
            subdirs = list(snaps_dir.iterdir())
        except OSError as exc:
            raise SaveBackupError(
                f"Failed to list snapshots directory: {exc}",
                code="scan_failed",
            ) from None
        for entry in subdirs:
            if entry.name.startswith(".tmp."):
                continue
            parsed = self._parse_manifest(entry, strict=False)
            if parsed is not None:
                items.append(parsed)
        items.sort(key=lambda item: (item["created_ns"], item["snapshot_id"]), reverse=True)
        return items

    def _sync_latest_sha256_locked(self, snapshots: list[dict[str, Any]] | None = None) -> None:
        """从磁盘现有快照刷新各存档最新 SHA-256 基线。"""
        items = self._scan_all_snapshots_locked() if snapshots is None else snapshots
        latest: dict[str, str] = {}
        for item in items:
            key = item["save_name"].casefold()
            if key not in latest:
                latest[key] = item["sha256"]
        self._latest_sha256 = latest
        self._baseline_loaded = True

    def _public_snapshot_dict(self, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "snapshot_id": item["snapshot_id"],
            "created_ns": item["created_ns"],
            "created_at": item["created_at"],
            "reason": item["reason"],
            "engine": item["engine"],
            "save_in_root": item["save_in_root"],
            "save_name": item["save_name"],
            "save_kind": item["save_kind"],
            "source_rel_path": item["source_rel_path"],
            "size": item["size"],
            "sha256": item["sha256"],
        }

    def _write_snapshot_locked(
        self,
        *,
        engine: str,
        save_in_root: bool,
        save_name: str,
        save_kind: str,
        source_rel_path: str,
        raw: bytes,
        sha256_hex: str,
        source_mtime_ns: int | None,
        reason: str,
    ) -> dict[str, Any]:
        """在 `backup_root/snapshots/` 下原子写入单份快照（先落临时目录再原子改名）。"""
        self._assert_backup_tree_safe()
        snaps_dir = self._snapshots_dir
        snaps_dir.mkdir(parents=True, exist_ok=True)
        self._assert_backup_tree_safe()

        safe_reason = _sanitize_reason(reason)
        created_ns = time.time_ns()
        while True:
            ts = datetime.fromtimestamp(created_ns // 10**9, tz=UTC).strftime("%Y%m%d_%H%M%S")
            snapshot_id = f"{ts}_{created_ns:019d}_{safe_reason}"
            final_dir = snaps_dir / snapshot_id
            if not os.path.lexists(final_dir):
                break
            created_ns += 1

        created_at = datetime.fromtimestamp(created_ns / 10**9, tz=UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        manifest = {
            "schema_version": _SNAPSHOT_SCHEMA_VERSION,
            "snapshot_id": snapshot_id,
            "created_ns": created_ns,
            "created_at": created_at,
            "reason": safe_reason,
            "engine": engine,
            "game_dir": str(self.game_dir),
            "save_in_root": save_in_root,
            "save_name": save_name,
            "save_kind": save_kind,
            "source_rel_path": source_rel_path,
            "size": len(raw),
            "sha256": sha256_hex,
            "source_mtime_ns": source_mtime_ns,
        }
        manifest_bytes = (
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")

        tmp_dir = snaps_dir / f".tmp.{snapshot_id}.{os.getpid()}.{threading.get_ident()}"
        tmp_dir.mkdir(parents=False, exist_ok=False)
        try:
            payload_tmp = tmp_dir / save_name
            with open(payload_tmp, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            manifest_tmp = tmp_dir / "manifest.json"
            with open(manifest_tmp, "wb") as fh:
                fh.write(manifest_bytes)
                fh.flush()
                os.fsync(fh.fileno())
            os.rename(tmp_dir, final_dir)
        except Exception:
            if os.path.lexists(tmp_dir):
                try:
                    _safe_remove_snapshot_dir(tmp_dir, snaps_dir)
                except (OSError, SaveBackupError):
                    pass
            raise

        self._last_backup_at = created_at
        return {
            "snapshot_id": snapshot_id,
            "created_ns": created_ns,
            "created_at": created_at,
            "reason": safe_reason,
            "engine": engine,
            "save_in_root": save_in_root,
            "save_name": save_name,
            "save_kind": save_kind,
            "source_rel_path": source_rel_path,
            "size": len(raw),
            "sha256": sha256_hex,
        }

    def _read_stable_save_bytes(self, file_path: Path) -> tuple[bytes, os.stat_result] | None:
        """安全读取存档文件字节，拦截超大文件与并发半截写入（torn read）。"""
        for attempt in range(2):
            if _is_link_or_junction(file_path):
                return None
            try:
                st1 = file_path.lstat()
            except OSError:
                return None
            if not stat.S_ISREG(st1.st_mode):
                return None
            if st1.st_size > _MAX_SAVE_FILE_BYTES:
                raise SaveBackupError(
                    f"Save file exceeds max allowed size ({_MAX_SAVE_FILE_BYTES} bytes): {file_path.name}",
                    code="save_too_large",
                )
            try:
                raw = file_path.read_bytes()
                st2 = file_path.lstat()
            except OSError:
                return None
            if (
                len(raw) == st1.st_size
                and st1.st_size == st2.st_size
                and st1.st_mtime_ns == st2.st_mtime_ns
            ):
                return raw, st2
            if attempt == 0:
                time.sleep(0.05)
        return None

    # ------------------------------------------------------------------
    # 公共接口：status / scan_once / list_snapshots / restore_snapshot / prune
    # ------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """返回当前游戏备份存储与探测状态摘要（严格零写盘）。"""
        with self._lock:
            policy = self._policy
            detected = detect_save_targets(
                self.game_dir,
                include_autosave=policy.include_autosave,
                include_system_save=policy.include_system_save,
            )
            snaps = self._scan_all_snapshots_locked()
            total_bytes = sum(item["size"] for item in snaps)
            return {
                "game_dir": str(self.game_dir),
                "backup_root": str(self.backup_root),
                "engine": detected["engine"],
                "supported": detected["supported"],
                "save_dir": detected["save_dir"],
                "save_dir_exists": detected["save_dir_exists"],
                "save_in_root": detected["save_in_root"],
                "save_count": detected["save_count"],
                "policy": policy.to_dict(),
                "enabled": policy.enabled,
                "snapshot_count": len(snaps),
                "total_bytes": total_bytes,
                "latest_snapshot": self._public_snapshot_dict(snaps[0]) if snaps else None,
                "last_scan_at": self._last_scan_at,
                "last_backup_at": self._last_backup_at,
                "last_error": self._last_error,
                "scan_runs": self._scan_runs,
            }

    def scan_once(self, *, force: bool = False, reason: str = "watch") -> dict[str, Any]:
        """执行单轮存档变更扫描与去重备份。

        - `force=False` 且 `policy.enabled=False` 时严格零写盘并立即返回；
        - 启用或 `force=True` 时仅对内容 SHA-256 变化的存档写盘并执行 `prune()`；
        - 轮询模式优先用 `os.stat` 指纹零内容读取跳过未变更存档。
        """
        if not _is_bool_strict(force):
            raise SaveBackupError(
                f"force must be a bool, got {type(force).__name__}",
                code="invalid_argument",
            )
        safe_reason = _sanitize_reason(reason)

        with self._lock:
            policy = self._policy
            if not force and not policy.enabled:
                return {
                    "scanned": False,
                    "enabled": False,
                    "forced": False,
                    "reason": safe_reason,
                    "engine": None,
                    "supported": None,
                    "created": [],
                    "created_count": 0,
                    "skipped_unchanged": 0,
                    "skipped_invalid": [],
                    "pruned": None,
                }

            detected = detect_save_targets(
                self.game_dir,
                include_autosave=policy.include_autosave,
                include_system_save=policy.include_system_save,
            )
            now_iso = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._last_scan_at = now_iso
            self._scan_runs += 1

            if not detected["supported"]:
                self._last_error = "unsupported_game_dir"
                if force:
                    raise SaveBackupError(
                        f"Unsupported or unrecognized RPG Maker game directory: {self.game_dir}",
                        code="unsupported_game_dir",
                    )
                return {
                    "scanned": True,
                    "enabled": policy.enabled,
                    "forced": False,
                    "reason": safe_reason,
                    "engine": detected["engine"],
                    "supported": False,
                    "created": [],
                    "created_count": 0,
                    "skipped_unchanged": 0,
                    "skipped_invalid": [],
                    "pruned": None,
                }

            if not self._baseline_loaded:
                self._sync_latest_sha256_locked()

            engine = detected["engine"]
            save_in_root = detected["save_in_root"]
            created: list[dict[str, Any]] = []
            skipped_unchanged = 0
            skipped_invalid: list[dict[str, str]] = []
            seen_keys: set[str] = set()

            for item in detected["saves"]:
                save_name = item["name"]
                save_key = save_name.casefold()
                seen_keys.add(save_key)
                cur_sig = (item["size"], item["mtime_ns"], item["ctime_ns"], item["ino"])

                cached = self._stat_cache.get(save_key)
                if (
                    not force
                    and cached is not None
                    and cached[:4] == cur_sig
                    and self._latest_sha256.get(save_key) == cached[4]
                ):
                    skipped_unchanged += 1
                    continue

                file_path = Path(item["path"])
                try:
                    read_res = self._read_stable_save_bytes(file_path)
                except SaveBackupError as exc:
                    skipped_invalid.append({"save_name": save_name, "error": exc.code})
                    continue
                if read_res is None:
                    skipped_invalid.append({"save_name": save_name, "error": "unstable_or_unreadable"})
                    continue
                raw, st_after = read_res

                # VX Ace 存档在落盘前执行 Marshal 4.8 完整性校验，避免备份写入中的半截损坏文件
                if engine == "vxace":
                    try:
                        parse_all_chunks(raw)
                    except MarshalError:
                        skipped_invalid.append({"save_name": save_name, "error": "invalid_marshal"})
                        continue

                digest = hashlib.sha256(raw).hexdigest()
                final_sig = (st_after.st_size, st_after.st_mtime_ns, st_after.st_ctime_ns, st_after.st_ino)

                if self._latest_sha256.get(save_key) == digest:
                    self._stat_cache[save_key] = (*final_sig, digest)
                    skipped_unchanged += 1
                    continue

                snap = self._write_snapshot_locked(
                    engine=engine,
                    save_in_root=save_in_root,
                    save_name=save_name,
                    save_kind=item["kind"],
                    source_rel_path=item["rel_path"],
                    raw=raw,
                    sha256_hex=digest,
                    source_mtime_ns=st_after.st_mtime_ns,
                    reason=safe_reason,
                )
                self._latest_sha256[save_key] = digest
                self._stat_cache[save_key] = (*final_sig, digest)
                created.append(snap)

            # 清理已从存档目录移除的文件对应的 stat 缓存（保留 _latest_sha256 用于磁盘快照去重）
            for stale_key in list(self._stat_cache.keys()):
                if stale_key not in seen_keys:
                    self._stat_cache.pop(stale_key, None)

            prune_receipt: dict[str, Any] | None = None
            if created:
                prune_receipt = self._prune_locked()

            self._last_error = None
            return {
                "scanned": True,
                "enabled": policy.enabled,
                "forced": force,
                "reason": safe_reason,
                "engine": engine,
                "supported": True,
                "save_dir": detected["save_dir"],
                "save_in_root": save_in_root,
                "created": created,
                "created_count": len(created),
                "skipped_unchanged": skipped_unchanged,
                "skipped_invalid": skipped_invalid,
                "pruned": prune_receipt,
            }

    def list_snapshots(
        self,
        *,
        limit: int = 30,
        save_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """按创建时间倒序返回快照清单（严格零写盘）。"""
        if not _is_int_strict(limit) or limit < 0:
            raise SaveBackupError(
                f"limit must be a non-negative int (not bool), got {limit!r}",
                code="invalid_limit",
            )
        filter_cf: str | None = None
        if save_name is not None:
            clean = _validate_single_save_name(save_name, expected_ext=None, field="save_name")
            filter_cf = clean.casefold()
        if limit == 0:
            return []

        with self._lock:
            items = self._scan_all_snapshots_locked()
            if filter_cf is not None:
                items = [it for it in items if it["save_name"].casefold() == filter_cf]
            return [self._public_snapshot_dict(it) for it in items[:limit]]

    def _prune_locked(self) -> dict[str, Any]:
        policy = self._policy
        max_bytes = policy.max_total_mb * 1024 * 1024
        snaps = self._scan_all_snapshots_locked()
        if not snaps:
            return {
                "pruned_count": 0,
                "removed_snapshot_ids": [],
                "freed_bytes": 0,
                "remaining_snapshots": 0,
                "remaining_bytes": 0,
                "max_snapshots": policy.max_snapshots,
                "max_total_mb": policy.max_total_mb,
            }

        kept = list(snaps)
        total_bytes = sum(it["size"] for it in kept)
        removed_ids: list[str] = []
        freed_bytes = 0
        snaps_dir = self._snapshots_dir

        while len(kept) > 1 and (len(kept) > policy.max_snapshots or total_bytes > max_bytes):
            victim = kept.pop()
            victim_dir = snaps_dir / victim["snapshot_id"]
            _safe_remove_snapshot_dir(victim_dir, snaps_dir)
            removed_ids.append(victim["snapshot_id"])
            freed_bytes += victim["size"]
            total_bytes -= victim["size"]

        if removed_ids:
            self._sync_latest_sha256_locked(kept)

        return {
            "pruned_count": len(removed_ids),
            "removed_snapshot_ids": removed_ids,
            "freed_bytes": freed_bytes,
            "remaining_snapshots": len(kept),
            "remaining_bytes": total_bytes,
            "max_snapshots": policy.max_snapshots,
            "max_total_mb": policy.max_total_mb,
        }

    def prune(self) -> dict[str, Any]:
        """按策略配额（`max_snapshots` 与 `max_total_mb`）滚动裁剪最旧快照。"""
        with self._lock:
            return self._prune_locked()

    def restore_snapshot(
        self,
        snapshot_id: str,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """安全恢复指定快照至游戏存档目录。

        全链路防线：
        1. 校验 `snapshot_id` 与 `manifest.json` 合法性；
        2. 校验备份字节实际长度与 SHA-256；
        3. VX Ace 存档额外执行 `parse_all_chunks(raw)` Marshal 4.8 完整性校验；
        4. 校验目标目录与目标文件均非 symlink/junction 且 `is_relative_to(game_dir)`；
        5. 非 `dry_run` 且目标存档已存在时，先在 `backup_root` 留存 `pre_restore` 快照；
        6. 通过同目录 `os.replace` 原子写回游戏存档。
        """
        if not _is_bool_strict(dry_run):
            raise SaveBackupError(
                f"dry_run must be a bool, got {type(dry_run).__name__}",
                code="invalid_argument",
            )
        clean_id = _validate_snapshot_id(snapshot_id)

        with self._lock:
            self._assert_backup_tree_safe()
            snaps_dir = self._snapshots_dir
            snap_dir = snaps_dir / clean_id
            if not os.path.lexists(snap_dir):
                raise SaveBackupError(
                    f"Snapshot not found: {clean_id}",
                    code="snapshot_not_found",
                )
            parsed = self._parse_manifest(snap_dir, strict=True)
            assert parsed is not None

            payload_path = Path(parsed["payload_path"])
            try:
                raw = payload_path.read_bytes()
            except OSError as exc:
                raise SaveBackupError(
                    f"Failed to read snapshot payload {clean_id}: {exc}",
                    code="corrupt_snapshot",
                ) from None

            if len(raw) != parsed["size"]:
                raise SaveBackupError(
                    f"Snapshot size mismatch for {clean_id}: expected {parsed['size']}, got {len(raw)}",
                    code="sha256_mismatch",
                )
            actual_sha256 = hashlib.sha256(raw).hexdigest()
            if actual_sha256 != parsed["sha256"]:
                raise SaveBackupError(
                    f"Snapshot SHA-256 mismatch for {clean_id}",
                    code="sha256_mismatch",
                )

            engine = parsed["engine"]
            save_name = parsed["save_name"]
            save_in_root = parsed["save_in_root"]

            if engine == "vxace":
                try:
                    parse_all_chunks(raw)
                except MarshalError as exc:
                    raise SaveBackupError(
                        f"VX Ace snapshot failed Marshal 4.8 validation: {exc}",
                        code="invalid_marshal",
                    ) from None

            # 复核游戏目录真实存在、非软链，并核对引擎布局
            live_game_dir = _resolve_safe_existing_dir(self.game_dir, field="game_dir")
            if live_game_dir != self.game_dir:
                raise SaveBackupError(
                    "game_dir identity changed unexpectedly",
                    code="unsafe_path",
                )

            detected = detect_save_targets(
                self.game_dir,
                include_autosave=True,
                include_system_save=True,
            )
            if detected["engine"] != "unknown" and detected["engine"] != engine:
                raise SaveBackupError(
                    f"Snapshot engine {engine!r} does not match game_dir engine {detected['engine']!r}",
                    code="engine_mismatch",
                )

            # 确定目标目录
            if engine == "vxace":
                target_dir = self.game_dir if save_in_root else (self.game_dir / "Save")
            elif engine == "mz":
                target_dir = self.game_dir / "save"
            else:
                src_rel = parsed["source_rel_path"].lower()
                if src_rel.startswith("www/save/"):
                    target_dir = self.game_dir / "www" / "save"
                elif detected["save_dir"] is not None:
                    target_dir = Path(detected["save_dir"])
                else:
                    target_dir = self.game_dir / "save"

            # 逐级校验目标目录链无 symlink/junction 且归属 game_dir
            _assert_no_link_in_rel_chain(self.game_dir, target_dir, field="restore_target_dir")
            if os.path.lexists(target_dir) and not target_dir.is_dir():
                raise SaveBackupError(
                    f"Restore target directory path is not a directory: {target_dir}",
                    code="invalid_restore_target",
                )

            resolved_target_dir = target_dir.resolve(strict=False)
            if not resolved_target_dir.is_relative_to(self.game_dir):
                raise SaveBackupError(
                    f"Restore target directory escapes game_dir: {target_dir}",
                    code="target_escapes_game_dir",
                )

            target_path = target_dir / save_name
            _assert_no_link_in_rel_chain(self.game_dir, target_path, field="restore_target")
            target_exists = os.path.lexists(target_path)
            if target_exists:
                try:
                    st_target = target_path.lstat()
                except OSError as exc:
                    raise SaveBackupError(
                        f"Cannot inspect restore target: {exc}",
                        code="invalid_restore_target",
                    ) from None
                if not stat.S_ISREG(st_target.st_mode):
                    raise SaveBackupError(
                        f"Restore target is not a regular file: {target_path}",
                        code="invalid_restore_target",
                    )

            resolved_target = target_path.resolve(strict=False)
            if (
                resolved_target.parent != resolved_target_dir
                or not resolved_target.is_relative_to(self.game_dir)
            ):
                raise SaveBackupError(
                    f"Restore target escapes game_dir: {target_path}",
                    code="target_escapes_game_dir",
                )

            target_rel_path = resolved_target.relative_to(self.game_dir).as_posix()
            if dry_run:
                return {
                    "ok": True,
                    "restored": False,
                    "dry_run": True,
                    "snapshot_id": clean_id,
                    "engine": engine,
                    "save_name": save_name,
                    "save_in_root": save_in_root,
                    "target_path": str(resolved_target),
                    "target_rel_path": target_rel_path,
                    "size": len(raw),
                    "sha256": actual_sha256,
                    "pre_restore_snapshot_id": None,
                    "will_create_pre_restore": target_exists,
                    "pruned": None,
                }

            pre_restore_snapshot_id: str | None = None
            if target_exists:
                existing_raw = resolved_target.read_bytes()
                existing_st = resolved_target.lstat()
                pre_snap = self._write_snapshot_locked(
                    engine=engine,
                    save_in_root=save_in_root,
                    save_name=save_name,
                    save_kind=parsed["save_kind"],
                    source_rel_path=target_rel_path,
                    raw=existing_raw,
                    sha256_hex=hashlib.sha256(existing_raw).hexdigest(),
                    source_mtime_ns=existing_st.st_mtime_ns,
                    reason="pre_restore",
                )
                pre_restore_snapshot_id = pre_snap["snapshot_id"]

            # 若原存档目录被删，安全补建（不触碰任何软链）
            if not target_dir.exists():
                target_dir.mkdir(parents=True, exist_ok=True)
                _assert_no_link_in_rel_chain(self.game_dir, target_dir, field="restore_target_dir")

            _atomic_write_bytes(resolved_target, raw)

            # 更新内存缓存，防止紧接着的自动轮询把刚刚恢复的内容误当新变化再次备份
            save_key = save_name.casefold()
            try:
                st_new = resolved_target.lstat()
                self._stat_cache[save_key] = (
                    st_new.st_size,
                    st_new.st_mtime_ns,
                    st_new.st_ctime_ns,
                    st_new.st_ino,
                    actual_sha256,
                )
            except OSError:
                self._stat_cache.pop(save_key, None)

            prune_receipt = self._prune_locked()
            # 恢复完成后将内存最新去重摘要固定为当前已恢复文件摘要，保证下轮静默，同时不影响后续真实改动捕获
            self._latest_sha256[save_key] = actual_sha256
            self._baseline_loaded = True

            return {
                "ok": True,
                "restored": True,
                "dry_run": False,
                "snapshot_id": clean_id,
                "engine": engine,
                "save_name": save_name,
                "save_in_root": save_in_root,
                "target_path": str(resolved_target),
                "target_rel_path": target_rel_path,
                "size": len(raw),
                "sha256": actual_sha256,
                "pre_restore_snapshot_id": pre_restore_snapshot_id,
                "will_create_pre_restore": target_exists,
                "pruned": prune_receipt,
            }

    # ------------------------------------------------------------------
    # 只读快照差异对比（VX Ace 语义级 + MV/MZ 安全元信息级）
    # ------------------------------------------------------------------

    def _load_verified_snapshot_locked(self, snapshot_id: str) -> tuple[dict[str, Any], bytes, str, float]:
        """严格校验并读取单份快照（manifest + 大小 + SHA-256，纯只读）。"""
        clean_id = _validate_snapshot_id(snapshot_id)
        snap_dir = self._snapshots_dir / clean_id
        if not os.path.lexists(snap_dir):
            raise SaveBackupError(
                f"Snapshot not found: {clean_id}",
                code="snapshot_not_found",
            )
        parsed = self._parse_manifest(snap_dir, strict=True)
        assert parsed is not None

        payload_path = Path(parsed["payload_path"])
        try:
            st = payload_path.lstat()
        except OSError as exc:
            raise SaveBackupError(
                f"Cannot stat snapshot payload {clean_id}: {exc}",
                code="corrupt_snapshot",
            ) from None
        if not stat.S_ISREG(st.st_mode):
            raise SaveBackupError(
                f"Snapshot payload is not a regular file: {clean_id}",
                code="corrupt_snapshot",
            )
        if st.st_size > _MAX_SAVE_FILE_BYTES:
            raise SaveBackupError(
                f"Snapshot payload exceeds max allowed size ({_MAX_SAVE_FILE_BYTES} bytes): {clean_id}",
                code="save_too_large",
            )
        try:
            raw = payload_path.read_bytes()
        except OSError as exc:
            raise SaveBackupError(
                f"Failed to read snapshot payload {clean_id}: {exc}",
                code="corrupt_snapshot",
            ) from None
        if len(raw) != parsed["size"]:
            raise SaveBackupError(
                f"Snapshot size mismatch for {clean_id}: expected {parsed['size']}, got {len(raw)}",
                code="sha256_mismatch",
            )
        actual_sha256 = hashlib.sha256(raw).hexdigest()
        if actual_sha256 != parsed["sha256"]:
            raise SaveBackupError(
                f"Snapshot SHA-256 mismatch for {clean_id}",
                code="sha256_mismatch",
            )
        return parsed, raw, actual_sha256, st.st_mtime

    def _resolve_current_save_for_snapshot_locked(self, parsed_a: Mapping[str, Any]) -> tuple[Path, str]:
        """为快照 A 安全定位游戏目录内对应的当前同名存档路径（严禁跟随 symlink/junction）。"""
        live_game_dir = _resolve_safe_existing_dir(self.game_dir, field="game_dir")
        if live_game_dir != self.game_dir:
            raise SaveBackupError(
                "game_dir identity changed unexpectedly",
                code="unsafe_path",
            )

        engine = str(parsed_a["engine"])
        save_name = str(parsed_a["save_name"])
        save_in_root = bool(parsed_a["save_in_root"])
        source_rel_path = str(parsed_a["source_rel_path"])

        detected = detect_save_targets(
            self.game_dir,
            include_autosave=True,
            include_system_save=True,
        )
        if detected["engine"] != "unknown" and detected["engine"] != engine:
            raise SaveBackupError(
                f"Snapshot engine {engine!r} does not match game_dir engine {detected['engine']!r}",
                code="engine_mismatch",
            )

        if engine == "vxace":
            target_dir = self.game_dir if save_in_root else (self.game_dir / "Save")
        elif engine == "mz":
            target_dir = self.game_dir / "save"
        else:
            if source_rel_path.lower().startswith("www/save/"):
                target_dir = self.game_dir / "www" / "save"
            elif detected["save_dir"] is not None:
                target_dir = Path(detected["save_dir"])
            else:
                target_dir = self.game_dir / "save"

        _assert_no_link_in_rel_chain(self.game_dir, target_dir, field="current_save_dir")
        resolved_target_dir = target_dir.resolve(strict=False)
        if not resolved_target_dir.is_relative_to(self.game_dir):
            raise SaveBackupError(
                f"Current save directory escapes game_dir: {target_dir}",
                code="target_escapes_game_dir",
            )

        target_path = target_dir / save_name
        _assert_no_link_in_rel_chain(self.game_dir, target_path, field="current_save")
        resolved_target = target_path.resolve(strict=False)
        if (
            resolved_target.parent != resolved_target_dir
            or not resolved_target.is_relative_to(self.game_dir)
        ):
            raise SaveBackupError(
                f"Current save escapes game_dir: {target_path}",
                code="target_escapes_game_dir",
            )
        rel_path = resolved_target.relative_to(self.game_dir).as_posix()
        return resolved_target, rel_path

    def _extract_vxace_semantic_snapshot(
        self,
        raw: bytes,
        ws: Any,
        db: Mapping[str, Any],
    ) -> dict[str, Any]:
        """复用 `marshal48` 与 `VxAceWorkspace` 提取单份 VX Ace `.rvdata2` 存档的语义状态。"""
        from .marshal48 import resolve_link, unwrap_bool, unwrap_int, unwrap_str

        chunks = parse_all_chunks(raw)
        header_info, (_, contents_hash, sr) = ws._locate_save_sections(chunks)

        party = ws._get_contents_obj(contents_hash, "party", sr)
        player = ws._get_contents_obj(contents_hash, "player", sr)
        gmap = ws._get_contents_obj(contents_hash, "map", sr)

        gold = unwrap_int(party[2].get("@gold"), sr) if party is not None else None
        raw_map_id = unwrap_int(gmap[2].get("@map_id"), sr) if gmap is not None else None
        player_x = unwrap_int(player[2].get("@x"), sr) if player is not None else None
        player_y = unwrap_int(player[2].get("@y"), sr) if player is not None else None

        pending_transfer: dict[str, Any] | None = None
        if player is not None and unwrap_bool(player[2].get("@transferring"), sr) is True:
            t_mid = unwrap_int(player[2].get("@new_map_id"), sr)
            t_x = unwrap_int(player[2].get("@new_x"), sr)
            t_y = unwrap_int(player[2].get("@new_y"), sr)
            if t_mid is not None and t_mid > 0:
                pending_transfer = {
                    "map_id": t_mid,
                    "map_name": db["maps"].get(t_mid, {}).get("name", ""),
                    "x": t_x,
                    "y": t_y,
                }

        party_actor_ids: list[int] = []
        if party is not None:
            pa_raw = party[2].get("@actors")
            pa_node = resolve_link(pa_raw, sr)
            while isinstance(pa_node, tuple) and pa_node and pa_node[0] in ("USERCLASS", "EXTENDED"):
                pa_node = resolve_link(pa_node[2], sr)
            if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "OBJ":
                pa_node = resolve_link(pa_node[2].get("@data"), sr)
            if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "ARRAY":
                for elem in pa_node[1]:
                    aid = unwrap_int(elem, sr)
                    if aid is not None:
                        party_actor_ids.append(aid)

        actors_by_id: dict[int, dict[str, Any]] = {}
        first_actor_level: int | None = None
        for actor_obj in ws._extract_actors_from_contents(contents_hash, sr):
            ivs = actor_obj[2]
            aid = unwrap_int(ivs.get("@actor_id"), sr)
            lvl_val, _ = ws._extract_actor_level(ivs.get("@level"), sr)
            if first_actor_level is None and lvl_val is not None:
                first_actor_level = lvl_val
            if aid is not None:
                actors_by_id[aid] = {
                    "actor_id": aid,
                    "name": unwrap_str(ivs.get("@name"), sr)[0] or "",
                    "level": lvl_val,
                }

        party_levels: list[dict[str, Any]] = []
        for aid in party_actor_ids:
            if aid in actors_by_id:
                party_levels.append(actors_by_id[aid])
        if not party_levels and actors_by_id:
            party_levels = [actors_by_id[aid] for aid in sorted(actors_by_id)[:4]]

        lead_level: int | None = None
        for row in party_levels:
            if row.get("level") is not None:
                lead_level = row["level"]
                break
        if lead_level is None:
            lead_level = first_actor_level

        _, switches = ws._extract_switches_state(contents_hash, sr)
        _, variables = ws._extract_variables_state(contents_hash, sr)

        inventory: dict[str, dict[int, int]] = {"items": {}, "weapons": {}, "armors": {}}
        if party is not None:
            for kind in ("items", "weapons", "armors"):
                _, counts = ws._extract_inventory_container(party[2].get(f"@{kind}"), sr)
                inventory[kind] = counts

        return {
            "header": {
                "playtime_s": header_info.get("playtime_s") if header_info else None,
                "frame_count": header_info.get("frame_count") if header_info else None,
                "lead_level": lead_level,
                "party_levels": party_levels,
            },
            "location": {
                "map_id": raw_map_id,
                "map_name": db["maps"].get(raw_map_id, {}).get("name", "") if raw_map_id is not None else "",
                "x": player_x,
                "y": player_y,
                "pending_transfer": pending_transfer,
            },
            "gold": gold,
            "switches": switches,
            "variables": variables,
            "inventory": inventory,
        }

    def diff_snapshots(
        self,
        snapshot_id_a: str,
        snapshot_id_b: str | None = None,
        *,
        max_changes: int = 200,
    ) -> dict[str, Any]:
        """只读对比两份快照，或对比 `snapshot_id_a` 与游戏目录内同名当前存档（零写盘）。

        - `snapshot_id_b is None`：对比 `snapshot_id_a` 与游戏目录当前同名存档；
        - `snapshot_id_b is not None`：对比快照 A 与快照 B；
        - VX Ace `.rvdata2`：复用 `marshal48` / `VxAceWorkspace` 解析并对比 `header`（游玩时间/等级）、
          `location`（`map_id`/`x`/`y`）、`gold_delta`、`switches_changed`、`variables_changed`、`items_changed`（含上限截断保护）；
        - MV / MZ（`.rpgsave` / `.rmmzsave`）：返回字节大小差、SHA-256、mtime 与安全元信息对比。
        """
        if not _is_int_strict(max_changes) or not (1 <= max_changes <= 2000):
            raise SaveBackupError(
                f"max_changes must be an int in 1..2000, got {max_changes!r}",
                code="invalid_argument",
            )
        clean_id_a = _validate_snapshot_id(snapshot_id_a)
        clean_id_b = _validate_snapshot_id(snapshot_id_b) if snapshot_id_b is not None else None

        with self._lock:
            self._assert_backup_tree_safe()
            parsed_a, raw_a, sha_a, mtime_a = self._load_verified_snapshot_locked(clean_id_a)
            engine = str(parsed_a["engine"])

            side_a: dict[str, Any] = {
                "source": "snapshot",
                "snapshot_id": clean_id_a,
                "save_name": parsed_a["save_name"],
                "save_kind": parsed_a["save_kind"],
                "source_rel_path": parsed_a["source_rel_path"],
                "created_at": parsed_a["created_at"],
                "created_ns": parsed_a["created_ns"],
                "size": len(raw_a),
                "sha256": sha_a,
                "mtime": mtime_a,
                "exists": True,
            }

            raw_b: bytes | None = None
            sha_b: str | None = None
            mtime_b: float | None = None
            exists_b = False

            if clean_id_b is not None:
                mode = "snapshot_vs_snapshot"
                parsed_b, raw_b, sha_b, mtime_b = self._load_verified_snapshot_locked(clean_id_b)
                if str(parsed_b["engine"]) != engine:
                    raise SaveBackupError(
                        f"Cannot diff snapshots of different engines: {engine!r} vs {parsed_b['engine']!r}",
                        code="engine_mismatch",
                    )
                exists_b = True
                side_b: dict[str, Any] = {
                    "source": "snapshot",
                    "snapshot_id": clean_id_b,
                    "save_name": parsed_b["save_name"],
                    "save_kind": parsed_b["save_kind"],
                    "source_rel_path": parsed_b["source_rel_path"],
                    "created_at": parsed_b["created_at"],
                    "created_ns": parsed_b["created_ns"],
                    "size": len(raw_b),
                    "sha256": sha_b,
                    "mtime": mtime_b,
                    "exists": True,
                }
            else:
                mode = "snapshot_vs_current"
                target_path, target_rel = self._resolve_current_save_for_snapshot_locked(parsed_a)
                if os.path.lexists(target_path):
                    try:
                        st_b = target_path.lstat()
                    except OSError as exc:
                        raise SaveBackupError(
                            f"Cannot inspect current save: {exc}",
                            code="invalid_path",
                        ) from None
                    if not stat.S_ISREG(st_b.st_mode):
                        raise SaveBackupError(
                            f"Current save is not a regular file: {target_path}",
                            code="invalid_path",
                        )
                    if st_b.st_size > _MAX_SAVE_FILE_BYTES:
                        raise SaveBackupError(
                            f"Current save exceeds max allowed size ({_MAX_SAVE_FILE_BYTES} bytes)",
                            code="save_too_large",
                        )
                    try:
                        raw_b = target_path.read_bytes()
                    except OSError as exc:
                        raise SaveBackupError(
                            f"Failed to read current save: {exc}",
                            code="invalid_path",
                        ) from None
                    sha_b = hashlib.sha256(raw_b).hexdigest()
                    mtime_b = st_b.st_mtime
                    exists_b = True
                    created_at_b: str | None = datetime.fromtimestamp(mtime_b, tz=UTC).strftime(
                        "%Y-%m-%dT%H:%M:%SZ"
                    )
                else:
                    created_at_b = None

                side_b = {
                    "source": "current",
                    "snapshot_id": None,
                    "save_name": parsed_a["save_name"],
                    "save_kind": parsed_a["save_kind"],
                    "source_rel_path": target_rel,
                    "created_at": created_at_b,
                    "created_ns": None,
                    "size": len(raw_b) if raw_b is not None else None,
                    "sha256": sha_b,
                    "mtime": mtime_b,
                    "exists": exists_b,
                }

            same_bytes = bool(exists_b and raw_b is not None and sha_a == sha_b and len(raw_a) == len(raw_b))
            size_delta: int | None = (len(raw_b) - len(raw_a)) if (exists_b and raw_b is not None) else None
            mtime_delta_sec: float | None = (
                round(mtime_b - mtime_a, 3) if (mtime_b is not None and mtime_a is not None) else None
            )

            result: dict[str, Any] = {
                "ok": True,
                "mode": mode,
                "engine": engine,
                "save_name": parsed_a["save_name"],
                "snapshot_id_a": clean_id_a,
                "snapshot_id_b": clean_id_b,
                "a": side_a,
                "b": side_b,
                "same_bytes": same_bytes,
                "size_delta": size_delta,
                "sha256": {
                    "a": sha_a,
                    "b": sha_b,
                    "same": bool(exists_b and sha_a == sha_b),
                },
                "mtime_delta_sec": mtime_delta_sec,
                "current_save_missing": bool(mode == "snapshot_vs_current" and not exists_b),
                "semantic_available": False,
                "header": None,
                "location": None,
                "gold_delta": None,
                "gold": None,
                "switches_changed": [],
                "switches_changed_total": 0,
                "switches_truncated": False,
                "variables_changed": [],
                "variables_changed_total": 0,
                "variables_truncated": False,
                "items_changed": [],
                "items_changed_total": 0,
                "items_truncated": False,
                "has_semantic_changes": None,
            }

            if engine != "vxace":
                return result

            # VX Ace 语义级对比（任何当前档损坏或缺失均优雅降级，绝不抛未捕获异常）
            from .vxace import VxAceError, VxAceWorkspace

            ws = VxAceWorkspace(self.game_dir)
            try:
                db = ws._load_db_name_maps()
            except (VxAceError, MarshalError, OSError, ValueError):
                db = {
                    "maps": {},
                    "items": {},
                    "weapons": {},
                    "armors": {},
                    "switches": {},
                    "variables": {},
                }

            try:
                sem_a = self._extract_vxace_semantic_snapshot(raw_a, ws, db)
            except (VxAceError, MarshalError, ValueError) as exc:
                result["semantic_error"] = f"snapshot_a parse failed: {exc}"
                return result

            if not exists_b or raw_b is None:
                result["header"] = {
                    "a": sem_a["header"],
                    "b": None,
                    "playtime_changed": True,
                    "lead_level_delta": None,
                }
                result["location"] = {
                    "a": sem_a["location"],
                    "b": None,
                    "changed": True,
                }
                result["gold"] = {"a": sem_a["gold"], "b": None, "delta": None, "changed": True}
                return result

            if same_bytes:
                sem_b = sem_a
            else:
                try:
                    sem_b = self._extract_vxace_semantic_snapshot(raw_b, ws, db)
                except (VxAceError, MarshalError, ValueError) as exc:
                    result["semantic_error"] = f"target_b parse failed: {exc}"
                    result["header"] = {
                        "a": sem_a["header"],
                        "b": None,
                        "playtime_changed": True,
                        "lead_level_delta": None,
                    }
                    result["location"] = {
                        "a": sem_a["location"],
                        "b": None,
                        "changed": True,
                    }
                    result["gold"] = {"a": sem_a["gold"], "b": None, "delta": None, "changed": True}
                    return result

            lvl_a = sem_a["header"]["lead_level"]
            lvl_b = sem_b["header"]["lead_level"]
            lead_level_delta = (lvl_b - lvl_a) if (_is_int_strict(lvl_a) and _is_int_strict(lvl_b)) else None

            gold_a = sem_a["gold"]
            gold_b = sem_b["gold"]
            gold_delta = (gold_b - gold_a) if (_is_int_strict(gold_a) and _is_int_strict(gold_b)) else None

            sw_a = sem_a["switches"]
            sw_b = sem_b["switches"]
            sw_all: list[dict[str, Any]] = []
            for sid in sorted(set(sw_a.keys()) | set(sw_b.keys())):
                va = sw_a.get(sid, False)
                vb = sw_b.get(sid, False)
                if va != vb:
                    sw_all.append(
                        {
                            "id": sid,
                            "name": db["switches"].get(sid, ""),
                            "before": va,
                            "after": vb,
                        }
                    )

            var_a = sem_a["variables"]
            var_b = sem_b["variables"]
            var_all: list[dict[str, Any]] = []
            for vid in sorted(set(var_a.keys()) | set(var_b.keys())):
                va = var_a.get(vid, 0)
                vb = var_b.get(vid, 0)
                if va != vb:
                    rec: dict[str, Any] = {
                        "id": vid,
                        "name": db["variables"].get(vid, ""),
                        "before": va,
                        "after": vb,
                    }
                    if _is_int_strict(va) and _is_int_strict(vb):
                        rec["delta"] = vb - va
                    var_all.append(rec)

            items_all: list[dict[str, Any]] = []
            for kind in ("items", "weapons", "armors"):
                ca = sem_a["inventory"][kind]
                cb = sem_b["inventory"][kind]
                name_table = db.get(kind, {})
                for iid in sorted(set(ca.keys()) | set(cb.keys())):
                    va = ca.get(iid, 0)
                    vb = cb.get(iid, 0)
                    if va != vb:
                        items_all.append(
                            {
                                "kind": kind,
                                "id": iid,
                                "name": name_table.get(iid, {}).get("name", ""),
                                "before": va,
                                "after": vb,
                                "delta": vb - va,
                            }
                        )

            loc_changed = (
                sem_a["location"]["map_id"] != sem_b["location"]["map_id"]
                or sem_a["location"]["x"] != sem_b["location"]["x"]
                or sem_a["location"]["y"] != sem_b["location"]["y"]
                or sem_a["location"]["pending_transfer"] != sem_b["location"]["pending_transfer"]
            )
            playtime_changed = (
                sem_a["header"]["playtime_s"] != sem_b["header"]["playtime_s"]
                or sem_a["header"]["frame_count"] != sem_b["header"]["frame_count"]
            )
            has_sem_changes = bool(
                playtime_changed
                or sem_a["header"]["party_levels"] != sem_b["header"]["party_levels"]
                or loc_changed
                or gold_a != gold_b
                or sw_all
                or var_all
                or items_all
            )

            result.update(
                {
                    "semantic_available": True,
                    "header": {
                        "a": sem_a["header"],
                        "b": sem_b["header"],
                        "playtime_changed": playtime_changed,
                        "lead_level_delta": lead_level_delta,
                    },
                    "location": {
                        "a": sem_a["location"],
                        "b": sem_b["location"],
                        "changed": loc_changed,
                    },
                    "gold_delta": gold_delta,
                    "gold": {
                        "a": gold_a,
                        "b": gold_b,
                        "delta": gold_delta,
                        "changed": gold_a != gold_b,
                    },
                    "switches_changed": sw_all[:max_changes],
                    "switches_changed_total": len(sw_all),
                    "switches_truncated": len(sw_all) > max_changes,
                    "variables_changed": var_all[:max_changes],
                    "variables_changed_total": len(var_all),
                    "variables_truncated": len(var_all) > max_changes,
                    "items_changed": items_all[:max_changes],
                    "items_changed_total": len(items_all),
                    "items_truncated": len(items_all) > max_changes,
                    "has_semantic_changes": has_sem_changes,
                }
            )
            return result


# ---------------------------------------------------------------------------
# 多游戏守护轮询调度器
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _WatchedGameEntry:
    key: str
    game_dir: Path
    backup_root: Path
    store: SaveAutoBackupStore
    next_due_monotonic: float
    last_watcher_error: str | None = None


class SaveBackupWatcher:
    """多游戏按独立策略轮询的轻量化守护备份调度器。

    - 默认不启动任何后台线程；仅当至少 1 个游戏配置 `enabled=True` 时懒启动单个 daemon 线程；
    - 当全部启用游戏被关闭或移除时自动停止回收后台线程；
    - 支持 `with SaveBackupWatcher() as watcher:` 与幂等 `stop()`，零 `ResourceWarning`。
    """

    def __init__(
        self,
        store_factory: Callable[..., SaveAutoBackupStore] | None = None,
    ) -> None:
        if store_factory is not None and not callable(store_factory):
            raise SaveBackupError(
                "store_factory must be callable or None",
                code="invalid_argument",
            )
        self._store_factory: Callable[..., SaveAutoBackupStore] = (
            store_factory if store_factory is not None else SaveAutoBackupStore
        )
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._entries: dict[str, _WatchedGameEntry] = {}
        self._thread: threading.Thread | None = None
        self._retired_threads: list[threading.Thread] = []
        self._stopped: bool = False

    def __enter__(self) -> SaveBackupWatcher:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _reap_retired_locked(self) -> None:
        self._retired_threads = [t for t in self._retired_threads if t.is_alive()]

    def _start_thread_locked(self) -> None:
        if self._stopped:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        thread = threading.Thread(
            target=self._loop,
            name="jizai-rpg-save-watcher",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _loop(self) -> None:
        while True:
            entry_to_run: _WatchedGameEntry | None = None
            with self._cond:
                if self._stopped:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    return

                enabled_entries = [
                    e for e in self._entries.values() if e.store.policy.enabled
                ]
                if not enabled_entries:
                    if self._thread is threading.current_thread():
                        self._thread = None
                    return

                now = time.monotonic()
                due_entries = [e for e in enabled_entries if e.next_due_monotonic <= now]
                if due_entries:
                    due_entries.sort(key=lambda e: e.next_due_monotonic)
                    entry_to_run = due_entries[0]
                    entry_to_run.next_due_monotonic = now + entry_to_run.store.policy.interval_sec
                else:
                    next_due = min(e.next_due_monotonic for e in enabled_entries)
                    wait_sec = max(0.0, next_due - now)
                    self._cond.wait(timeout=wait_sec)
                    continue

            if entry_to_run is not None:
                err_msg: str | None = None
                try:
                    entry_to_run.store.scan_once(force=False, reason="watch")
                except Exception as exc:  # 后台守护永不因单游戏异常崩溃
                    err_msg = f"{type(exc).__name__}: {exc}"
                with self._cond:
                    current = self._entries.get(entry_to_run.key)
                    if current is entry_to_run:
                        current.last_watcher_error = err_msg

    def _lookup_key_for_existing_or_missing(self, game_dir: Path | str) -> str:
        text = _validate_local_path_text(game_dir, field="game_dir")
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise SaveBackupError(
                f"game_dir expanded to UNC or device path: {expanded!r}",
                code="unsafe_path",
            )
        if os.path.lexists(expanded):
            if _is_link_or_junction(expanded):
                raise SaveBackupError(
                    f"game_dir must not be a symlink or junction: {expanded}",
                    code="symlink_not_allowed",
                )
            resolved = expanded.resolve(strict=True)
            return _norm_dir_key(resolved)
        return _norm_dir_key(expanded.resolve(strict=False))

    def configure_game(
        self,
        game_dir: Path | str,
        backup_root: Path | str,
        policy: SaveBackupPolicy | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """注册或更新单游戏的自动备份策略。

        - 若策略为 `enabled=False` 且无其他启用游戏，绝不启动后台线程；
        - 若策略切换为 `enabled=True`，懒启动后台守护线程并安排首轮扫描；
        - 若全部游戏切换为 `enabled=False`，唤醒并干净回收后台线程。
        """
        resolved_game = _resolve_safe_existing_dir(game_dir, field="game_dir")
        resolved_backup = _resolve_safe_backup_root(backup_root, resolved_game)
        key = _norm_dir_key(resolved_game)

        thread_to_join: threading.Thread | None = None
        with self._cond:
            if self._stopped:
                raise SaveBackupError("Watcher has been stopped", code="watcher_stopped")
            self._reap_retired_locked()
            existing = self._entries.get(key)
            base_policy = existing.store.policy if existing is not None else None
            resolved_policy = _coerce_policy(policy, base=base_policy)

            if existing is not None and existing.backup_root == resolved_backup:
                was_enabled = existing.store.policy.enabled
                existing.store.update_policy(resolved_policy)
                if resolved_policy.enabled and not was_enabled:
                    existing.next_due_monotonic = time.monotonic()
                elif resolved_policy.enabled:
                    # 若间隔被调短，立即收紧下次触发点
                    now = time.monotonic()
                    cap = now + resolved_policy.interval_sec
                    if existing.next_due_monotonic > cap:
                        existing.next_due_monotonic = cap
                entry = existing
            else:
                store = self._store_factory(
                    resolved_game,
                    resolved_backup,
                    policy=resolved_policy,
                )
                entry = _WatchedGameEntry(
                    key=key,
                    game_dir=resolved_game,
                    backup_root=resolved_backup,
                    store=store,
                    next_due_monotonic=time.monotonic(),
                )
                self._entries[key] = entry

            any_enabled = any(e.store.policy.enabled for e in self._entries.values())
            if any_enabled:
                self._start_thread_locked()
                self._cond.notify_all()
            else:
                if self._thread is not None:
                    thread_to_join = self._thread
                    self._retired_threads.append(thread_to_join)
                    self._cond.notify_all()

            store_ref = entry.store

        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=5.0)
            with self._cond:
                self._reap_retired_locked()

        status = store_ref.status()
        with self._cond:
            status["watcher_running"] = bool(self._thread is not None and self._thread.is_alive())
        return status

    def remove_game(self, game_dir: Path | str) -> bool:
        """移除游戏监控登记；若不再有启用游戏则自动回收后台线程。"""
        key = self._lookup_key_for_existing_or_missing(game_dir)
        thread_to_join: threading.Thread | None = None
        with self._cond:
            removed = self._entries.pop(key, None) is not None
            if removed:
                any_enabled = any(e.store.policy.enabled for e in self._entries.values())
                if not any_enabled and self._thread is not None:
                    thread_to_join = self._thread
                    self._retired_threads.append(thread_to_join)
                self._cond.notify_all()

        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=5.0)
            with self._cond:
                self._reap_retired_locked()
        return removed

    def get_store(self, game_dir: Path | str) -> SaveAutoBackupStore:
        """获取已注册游戏对应的 `SaveAutoBackupStore` 实例。"""
        key = self._lookup_key_for_existing_or_missing(game_dir)
        with self._cond:
            entry = self._entries.get(key)
            if entry is None:
                raise SaveBackupError(
                    f"Game is not configured in watcher: {game_dir}",
                    code="game_not_configured",
                )
            return entry.store

    def run_now(self, game_dir: Path | str, *, force: bool = True) -> dict[str, Any]:
        """立即对指定已注册游戏执行一次扫描与变更备份。"""
        if not _is_bool_strict(force):
            raise SaveBackupError(
                f"force must be a bool, got {type(force).__name__}",
                code="invalid_argument",
            )
        key = self._lookup_key_for_existing_or_missing(game_dir)
        with self._cond:
            entry = self._entries.get(key)
            if entry is None:
                raise SaveBackupError(
                    f"Game is not configured in watcher: {game_dir}",
                    code="game_not_configured",
                )
            store = entry.store

        receipt = store.scan_once(force=force, reason="manual")
        with self._cond:
            current = self._entries.get(key)
            if current is not None and current.store is store and store.policy.enabled:
                current.next_due_monotonic = time.monotonic() + store.policy.interval_sec
                self._cond.notify_all()
        return receipt

    def get_status(self, game_dir: Path | str | None = None) -> dict[str, Any]:
        """查询全部或单游戏守护备份状态（严格零写盘）。"""
        if game_dir is not None:
            key = self._lookup_key_for_existing_or_missing(game_dir)
            with self._cond:
                entry = self._entries.get(key)
                if entry is None:
                    raise SaveBackupError(
                        f"Game is not configured in watcher: {game_dir}",
                        code="game_not_configured",
                    )
                store = entry.store
                watcher_err = entry.last_watcher_error
                running = bool(self._thread is not None and self._thread.is_alive())
            info = store.status()
            info["watcher_running"] = running
            if watcher_err is not None and info.get("last_error") is None:
                info["last_error"] = watcher_err
            return info

        with self._cond:
            snapshot_entries = [
                (e.game_dir, e.store, e.last_watcher_error)
                for e in self._entries.values()
            ]
            running = bool(self._thread is not None and self._thread.is_alive())
            stopped = self._stopped

        games: dict[str, dict[str, Any]] = {}
        for gdir, store, watcher_err in snapshot_entries:
            info = store.status()
            info["watcher_running"] = running
            if watcher_err is not None and info.get("last_error") is None:
                info["last_error"] = watcher_err
            games[str(gdir)] = info

        return {
            "running": running,
            "stopped": stopped,
            "game_count": len(games),
            "enabled_game_count": sum(1 for item in games.values() if item["enabled"]),
            "games": games,
        }

    def stop(self, *, timeout: float = 5.0) -> None:
        """幂等停止后台守护线程并干净 `join`，确保零残留线程与零 `ResourceWarning`。"""
        if not _is_real_number_strict(timeout) or timeout < 0:
            raise SaveBackupError(
                f"timeout must be a non-negative finite number, got {timeout!r}",
                code="invalid_argument",
            )
        threads_to_join: list[threading.Thread] = []
        with self._cond:
            self._stopped = True
            if self._thread is not None:
                threads_to_join.append(self._thread)
            threads_to_join.extend(self._retired_threads)
            self._cond.notify_all()

        seen: set[int] = set()
        cur = threading.current_thread()
        for t in threads_to_join:
            if id(t) in seen or t is cur:
                continue
            seen.add(id(t))
            t.join(timeout=float(timeout))

        with self._cond:
            if self._thread is not None and not self._thread.is_alive():
                self._thread = None
            self._reap_retired_locked()


__all__ = [
    "SaveAutoBackupStore",
    "SaveBackupError",
    "SaveBackupPolicy",
    "SaveBackupWatcher",
    "detect_save_targets",
]
