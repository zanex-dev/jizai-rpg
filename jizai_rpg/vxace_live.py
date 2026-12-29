"""RPG Maker VX Ace（RGSS3 / 32-bit Ruby 1.9.2）只读实时内存探针。

设计原则与安全红线：
- **100% 复用自在法原生内存底座**：零 `ctypes` 进程内存调用，所有进程列举与只读内存扫描均经由
  `jizaihou` 的 `Win32ProcessMemoryBackend` / `NativeProcessSlot`（`scan_struct` / `scan_first` / `inspect`）；
- **零硬依赖洁净室**：顶层不导入 `jizaihou`，全部按需懒导入，缺失时抛出含明确指引的 `VxAceLiveError`；
- **严格只读、零写入**：自建 `NativeProcessSlot` 强制锁定 `inspect_only=True, pointer_size=4`，
  绝不写游戏进程内存，上下文退出或构造异常必关闭自建槽位句柄，保证零 `ResourceWarning`；
- **1GB 大进程性能友好**：按 `RObject.numiv` 精确锚点逐候选走 C 级 `bytes.find` 快速路径，命中即早停，
  并支持存档动态校准 ivar 槽位布局与运行态扩容偏移兼容。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import math
import ntpath
import os
from pathlib import Path
from typing import Any

from .marshal48 import (
    MarshalError,
    MarshalReader,
    parse_all_chunks,
    resolve_link,
    unwrap_str,
)
from .vxace import VxAceError
from .vxace_map import analyze_map_routes


class VxAceLiveError(VxAceError):
    """RPG Maker VX Ace 只读实时内存探针错误。"""


# 32 位 Ruby 1.9.2 (RGSS3) 基础类型与标志位常量
_RUBY_T_MASK: int = 0x1F
_RUBY_T_OBJECT: int = 0x01
_RUBY_T_CLASS: int = 0x02
_RUBY_T_FLOAT: int = 0x04
_RUBY_T_STRING: int = 0x05
_RUBY_T_ARRAY: int = 0x07
_RUBY_T_HASH: int = 0x08

_RUBY_FL_USER1: int = 0x2000  # ROBJECT_EMBED / RSTRING_NOEMBED
_RUBY_ROBJECT_HEAP_MASK: int = 0xFFFF201F
_RUBY_ROBJECT_HEAP_EXPECTED: int = _RUBY_T_OBJECT  # T_OBJECT, 非嵌入, 高 16 位为 0
_RUBY_RSTRING_HEAP_MASK: int = _RUBY_FL_USER1 | _RUBY_T_MASK
_RUBY_RSTRING_HEAP_EXPECTED: int = _RUBY_FL_USER1 | _RUBY_T_STRING

_RUBY_QFALSE: int = 0
_RUBY_QTRUE: int = 2
_RUBY_QNIL: int = 4

_VALID_DIRECTIONS: tuple[int, ...] = (2, 4, 6, 8)
_PLAYER_COORD_MIN: int = 0
_PLAYER_COORD_MAX: int = 400
_MAP_ID_MIN: int = 1
_MAP_ID_MAX: int = 9999
_PARTY_NUM_MAX: int = 999_999_999
_MOVE_SPEED_MIN: int = 1
_MOVE_SPEED_MAX: int = 10

_MAX_ANCHOR_HITS_PER_PAGE: int = 500_000
_MAX_SCAN_PAGES: int = 4
_MAX_HEAP_RSTRING_PROBES: int = 64
_MAX_RSTRING_READ_LEN: int = 256

# 标准 RGSS3 默认实例变量槽位索引与基线 numiv
DEFAULT_GAME_MAP_IVARS: dict[str, int] = {
    "@map_id": 2,
    "@events": 3,
    "@display_x": 4,
    "@display_y": 5,
    "@vehicles": 6,
    "@tileset_id": 9,
}
DEFAULT_GAME_MAP_NUMIV: int = 28

DEFAULT_GAME_PLAYER_IVARS: dict[str, int] = {
    "@id": 0,
    "@x": 1,
    "@y": 2,
    "@tile_id": 5,
    "@character_name": 6,
    "@move_speed": 8,
    "@opacity": 13,
    "@direction": 15,
}
DEFAULT_GAME_PLAYER_NUMIV: int = 45

DEFAULT_GAME_PARTY_IVARS: dict[str, int] = {
    "@in_battle": 0,
    "@gold": 2,
    "@steps": 3,
}
DEFAULT_GAME_PARTY_NUMIV: int = 12

_SAVE_CONTENT_MARKERS: frozenset[str] = frozenset(
    {"party", "system", "actors", "switches", "variables", "map", "player"}
)
_PARTY_CONTAINER_IVARS: tuple[str, ...] = ("@items", "@weapons", "@armors", "@actors")
_AST_TAG_TO_RUBY_TYPE: dict[str, int] = {
    "HASH": _RUBY_T_HASH,
    "ARRAY": _RUBY_T_ARRAY,
    "OBJ": _RUBY_T_OBJECT,
}


# ---------------------------------------------------------------------------
# 内部懒导入与安全校验工具
# ---------------------------------------------------------------------------


def _is_int_strict(value: Any) -> bool:
    return type(value) is int


def _validate_pid(pid: Any) -> int:
    if not _is_int_strict(pid) or not (0 < pid <= 0xFFFFFFFF):
        raise ValueError(f"pid must be a positive 32-bit integer, got {pid!r}")
    return pid


def _validate_goal(goal: Any) -> tuple[int, int]:
    if not isinstance(goal, (tuple, list)) or len(goal) != 2:
        raise ValueError(f"goal must be a 2-element (x, y) int coordinate, got {goal!r}")
    gx, gy = goal[0], goal[1]
    if not _is_int_strict(gx) or not _is_int_strict(gy):
        raise ValueError(f"goal coordinates must be ints (not bool), got {goal!r}")
    return (gx, gy)


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return False
    return False


def _is_unc_or_device_path(text: str) -> bool:
    """拦截 Windows UNC 网络路径与设备命名空间前缀。"""
    if len(text) >= 2 and text[0] in ("\\", "/") and text[1] in ("\\", "/"):
        return True
    norm = text.replace("/", "\\").lower()
    return (
        norm.startswith("\\\\")
        or norm.startswith("\\\\?\\unc\\")
        or norm.startswith("\\\\.\\")
    )


def _strip_extended_local_prefix(text: str) -> str | None:
    """校验符号链接/目录联接目标为本机路径（允许 Windows 联接返回的 `\\\\?\\X:\\...`，严格拒绝 UNC/设备路径）。"""
    if not isinstance(text, str) or not text or "\x00" in text or any(ord(ch) < 32 for ch in text):
        return None
    norm = text.replace("/", "\\")
    if norm.lower().startswith("\\\\?\\unc\\") or norm.startswith("\\\\.\\"):
        return None
    if norm.startswith("\\\\?\\"):
        rest = norm[4:]
        if len(rest) >= 2 and rest[0].isascii() and rest[0].isalpha() and rest[1] == ":":
            if len(rest) == 2 or rest[2] == "\\":
                return rest
        return None
    if _is_unc_or_device_path(text):
        return None
    return text


def _is_valid_real_vxace_root(root_dir: Path) -> bool:
    """判断 `root_dir` 是否为本机真实（非符号链接/非联接）的 VX Ace 游戏根目录。"""
    try:
        if _is_unc_or_device_path(str(root_dir)):
            return False
        if _is_link_or_junction(root_dir) or not root_dir.is_dir():
            return False
        data_dir = root_dir / "Data"
        if not _is_link_or_junction(data_dir) and data_dir.exists():
            resolved_data = data_dir.resolve()
            if (
                not _is_unc_or_device_path(str(resolved_data))
                and resolved_data.is_dir()
                and resolved_data.parent == root_dir
            ):
                for marker in ("System.rvdata2", "Tilesets.rvdata2", "MapInfos.rvdata2"):
                    m_path = resolved_data / marker
                    if not _is_link_or_junction(m_path) and m_path.is_file():
                        return True
        for entry in root_dir.iterdir():
            if not _is_link_or_junction(entry) and entry.name.lower().endswith(".rgss3a") and entry.is_file():
                return True
    except OSError:
        return False
    return False


def resolve_readonly_game_dir(raw_path: str | Path) -> dict[str, Any] | None:
    """纯只读辅助函数：安全识别合规游戏根目录或 MTool 临时联接包装目录（绝不影响任何写路径红线）。

    - 严格在任何 `resolve()` / `readlink()` 前后拒绝 UNC 网络路径与设备命名空间；
    - 若目标目录本身是真实 VX Ace 根目录，返回 `via_symlink_wrapper=False`；
    - 若目标目录本身或其 `Data/`、`Save/` 子目录是联接/软链指向本机真实 VX Ace 根目录，
      安全提取并校验真实目标根目录后返回 `via_symlink_wrapper=True`；
    - 不存在、非 VX Ace 目录或目标不合法时返回 `None`。
    """
    if isinstance(raw_path, str):
        text = raw_path.strip()
    elif isinstance(raw_path, Path):
        text = str(raw_path).strip()
    else:
        return None
    if not text or "\x00" in text or any(ord(ch) < 32 for ch in text):
        return None
    if _is_unc_or_device_path(text):
        return None

    candidate = Path(text)
    try:
        exists_link = os.path.lexists(candidate)
    except OSError:
        return None
    if not exists_link:
        return None

    # 若传入的是可执行文件/普通文件（如 Game.exe），取其父目录
    try:
        if not _is_link_or_junction(candidate) and candidate.is_file():
            candidate = candidate.parent
    except OSError:
        return None

    # 1. 候选目录本身是联接/软链
    if _is_link_or_junction(candidate):
        try:
            link_target = os.readlink(candidate)
        except OSError:
            return None
        if _strip_extended_local_prefix(link_target) is None:
            return None
        try:
            real_root = candidate.resolve(strict=True)
        except OSError:
            return None
        if _is_valid_real_vxace_root(real_root):
            return {
                "game_dir": str(candidate),
                "resolved_game_dir": str(real_root),
                "via_symlink_wrapper": True,
            }
        return None

    try:
        resolved_cand = candidate.resolve(strict=True)
    except OSError:
        return None
    if _is_unc_or_device_path(str(resolved_cand)) or not resolved_cand.is_dir():
        return None

    # 2. 候选目录本身即是真实 VX Ace 根目录
    if _is_valid_real_vxace_root(resolved_cand):
        return {
            "game_dir": str(resolved_cand),
            "resolved_game_dir": str(resolved_cand),
            "via_symlink_wrapper": False,
        }

    # 3. MTool 风格临时包装目录：Data/ 或 Save/ 为联接/软链指向真实游戏目录
    for sub_name in ("Data", "Save"):
        child = resolved_cand / sub_name
        try:
            if not os.path.lexists(child) or not _is_link_or_junction(child):
                continue
            link_target = os.readlink(child)
        except OSError:
            continue
        if _strip_extended_local_prefix(link_target) is None:
            return None
        try:
            target_sub = child.resolve(strict=True)
        except OSError:
            continue
        if (
            _is_unc_or_device_path(str(target_sub))
            or _is_link_or_junction(target_sub)
            or not target_sub.is_dir()
        ):
            continue
        if target_sub.name.casefold() != sub_name.casefold():
            continue
        target_root = target_sub.parent
        if target_root != target_sub and _is_valid_real_vxace_root(target_root):
            return {
                "game_dir": str(resolved_cand),
                "resolved_game_dir": str(target_root),
                "via_symlink_wrapper": True,
            }

    return None


def _resolve_safe_game_dir(game_dir: str | Path) -> Path:
    """安全解析 `game_dir`，严格拒绝空串、NUL 字节、符号链接与目录联接。"""
    if isinstance(game_dir, str):
        if not game_dir.strip() or "\x00" in game_dir:
            raise ValueError("game_dir must be a valid non-empty path")
        raw = Path(game_dir)
    elif isinstance(game_dir, Path):
        if "\x00" in str(game_dir):
            raise ValueError("game_dir must not contain null bytes")
        raw = game_dir
    else:
        raise ValueError(f"game_dir must be str or Path, got {type(game_dir).__name__}")

    if _is_link_or_junction(raw):
        raise ValueError(f"game_dir must not be a symlink or junction: {raw}")

    resolved = raw.resolve()
    if not resolved.is_dir():
        raise FileNotFoundError(f"Game directory not found: {resolved}")
    return resolved


def _import_win32_backend() -> Any:
    """按需懒加载 `jizaihou.backends.win32_memory.Win32ProcessMemoryBackend`。"""
    try:
        from jizaihou.backends.win32_memory import Win32ProcessMemoryBackend
    except ImportError as exc:
        raise VxAceLiveError(
            "Live VX Ace process probing requires 'jizaihou'. "
            "Install jizaihou or add it to PYTHONPATH before calling vxace_live."
        ) from exc
    return Win32ProcessMemoryBackend


def _import_native_slot() -> Any:
    """按需懒加载 `jizaihou.state.native_slot.NativeProcessSlot` 并确认支持 `scan_struct`。"""
    try:
        from jizaihou.state.native_slot import NativeProcessSlot
    except ImportError as exc:
        raise VxAceLiveError(
            "Live VX Ace memory probing requires 'jizaihou' (NativeProcessSlot.scan_struct). "
            "Install jizaihou or add it to PYTHONPATH before using VxAceLiveProbe."
        ) from exc
    if not callable(getattr(NativeProcessSlot, "scan_struct", None)):
        raise VxAceLiveError(
            "Installed 'jizaihou' does not provide NativeProcessSlot.scan_struct; please upgrade jizaihou."
        )
    return NativeProcessSlot


# ---------------------------------------------------------------------------
# 候选 numiv 生成与 Marshal 存档辅助解析
# ---------------------------------------------------------------------------


def _candidate_numivs(base_n: int, *, min_numiv: int) -> tuple[int, ...]:
    """按存档基线与常见运行态扩容偏移生成去重保序的 `RObject.numiv` 精确扫描序列。"""
    offsets = (
        0, 5, 4, 1, 2, 3,
        6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16,
        -1, -2, -3, -4,
    )
    out: list[int] = []
    seen: set[int] = set()
    for delta in offsets:
        val = base_n + delta
        if val >= min_numiv and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def _strip_wrappers(node: Any, reader: MarshalReader) -> Any:
    """解开 LINK / USERCLASS / EXTENDED / 非字符串 IVAR 包装。"""
    cur = resolve_link(node, reader)
    while isinstance(cur, tuple) and cur:
        tag = cur[0]
        if tag in ("USERCLASS", "EXTENDED"):
            cur = resolve_link(cur[2], reader)
        elif tag == "IVAR" and isinstance(cur[1], tuple) and cur[1] and cur[1][0] != "STR":
            cur = resolve_link(cur[1], reader)
        else:
            break
    return cur


def _hash_key_names(hash_node: Any, reader: MarshalReader) -> set[str]:
    node = _strip_wrappers(hash_node, reader)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return set()
    names: set[str] = set()
    for k, _ in node[1]:
        rk = resolve_link(k, reader)
        if isinstance(rk, tuple) and rk:
            if rk[0] == "SYM":
                names.add(rk[1])
            elif rk[0] in ("STR", "IVAR"):
                s = unwrap_str(rk, reader)[0]
                if s is not None:
                    names.add(s)
    return names


def _hash_lookup_key(hash_node: Any, key_name: str, reader: MarshalReader) -> Any:
    node = _strip_wrappers(hash_node, reader)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return None
    for k, v in node[1]:
        rk = resolve_link(k, reader)
        if isinstance(rk, tuple) and rk:
            if rk[0] == "SYM" and rk[1] == key_name:
                return v
            if rk[0] in ("STR", "IVAR"):
                if unwrap_str(rk, reader)[0] == key_name:
                    return v
    return None


def _locate_contents_chunk(
    chunks: list[tuple[int, Any, MarshalReader]],
) -> tuple[Any, MarshalReader] | None:
    best: tuple[Any, MarshalReader] | None = None
    best_score = 0
    for _, root, sr in chunks:
        score = len(_hash_key_names(root, sr) & _SAVE_CONTENT_MARKERS)
        if score > best_score:
            best_score = score
            best = (root, sr)
    return best


def _default_layout(game_dir: Path | None) -> dict[str, Any]:
    return {
        "source": "default",
        "game_dir": str(game_dir) if game_dir is not None else None,
        "save_file": None,
        "save_name": None,
        "character_name_hint": None,
        "game_map": {
            "numiv": DEFAULT_GAME_MAP_NUMIV,
            "ivars": dict(DEFAULT_GAME_MAP_IVARS),
        },
        "game_player": {
            "numiv": DEFAULT_GAME_PLAYER_NUMIV,
            "ivars": dict(DEFAULT_GAME_PLAYER_IVARS),
        },
        "game_party": {
            "numiv": DEFAULT_GAME_PARTY_NUMIV,
            "ivars": dict(DEFAULT_GAME_PARTY_IVARS),
            "container_type_tags": {},
        },
    }


def _collect_save_candidates(resolved_game_dir: Path) -> list[tuple[int, str, Path]]:
    """收集 `Save/` 与游戏根目录下的 `Save*.rvdata2` / `AutoSave*.rvdata2`，按修改时间倒序排列。"""
    search_dirs: list[Path] = []
    save_subdir = resolved_game_dir / "Save"
    if not _is_link_or_junction(save_subdir) and save_subdir.exists():
        resolved_sub = save_subdir.resolve()
        if resolved_sub.is_dir() and resolved_sub.parent == resolved_game_dir:
            search_dirs.append(resolved_sub)
    search_dirs.append(resolved_game_dir)

    seen_paths: set[Path] = set()
    candidates: list[tuple[int, str, Path]] = []
    for directory in search_dirs:
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if _is_link_or_junction(entry):
                continue
            low = entry.name.lower()
            if not low.endswith(".rvdata2"):
                continue
            if not (low.startswith("save") or low.startswith("autosave")):
                continue
            resolved_entry = entry.resolve()
            if not resolved_entry.is_relative_to(resolved_game_dir):
                continue
            if resolved_entry in seen_paths or not resolved_entry.is_file():
                continue
            seen_paths.add(resolved_entry)
            try:
                mtime_ns = resolved_entry.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime_ns, low, resolved_entry))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates


def _parse_map_names_safe_file(info_path: Path, *, id_offset: int = 0) -> dict[int, str]:
    chunks = parse_all_chunks(info_path.read_bytes())
    root, sr = chunks[0][1], chunks[0][2]
    node = _strip_wrappers(root, sr)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return {}
    names: dict[int, str] = {}
    for k, v in node[1]:
        rk = resolve_link(k, sr)
        if not (isinstance(rk, tuple) and rk and rk[0] == "INT"):
            continue
        mid = rk[1]
        obj = resolve_link(v, sr)
        if isinstance(obj, tuple) and obj and obj[0] == "OBJ":
            names[id_offset + mid] = unwrap_str(obj[2].get("@name"), sr)[0] or ""
    return names


def _load_map_names_safe(resolved_game_dir: Path) -> dict[int, str]:
    """安全只读解析主卷及多卷扩展 `MapInfos.rvdata2`，单卷缺失或损坏时优雅忽略。"""
    data_dir = resolved_game_dir / "Data"
    if _is_link_or_junction(data_dir):
        return {}
    try:
        resolved_data = data_dir.resolve()
        if not resolved_data.is_dir() or resolved_data.parent != resolved_game_dir:
            return {}
    except OSError:
        return {}

    names: dict[int, str] = {}
    try:
        raw_path = resolved_data / "MapInfos.rvdata2"
        if not _is_link_or_junction(raw_path):
            info_path = raw_path.resolve()
            if info_path.parent == resolved_data and info_path.is_file():
                names.update(_parse_map_names_safe_file(info_path, id_offset=0))
    except (MarshalError, VxAceError, OSError, ValueError):
        pass

    for div in range(1, 10):
        vol_name = "Map" if div == 1 else f"Map{div}"
        try:
            raw_vol = resolved_data / vol_name
            if _is_link_or_junction(raw_vol) or not raw_vol.exists():
                continue
            resolved_vol = raw_vol.resolve()
            if resolved_vol.parent != resolved_data or not resolved_vol.is_dir():
                continue
            raw_sub = resolved_vol / "Data"
            if _is_link_or_junction(raw_sub) or not raw_sub.exists():
                continue
            resolved_sub = raw_sub.resolve()
            if resolved_sub.parent != resolved_vol or not resolved_sub.is_dir():
                continue
            raw_info = resolved_sub / "MapInfos.rvdata2"
            if _is_link_or_junction(raw_info) or not raw_info.exists():
                continue
            info_path = raw_info.resolve()
            if info_path.parent == resolved_sub and info_path.is_file():
                for global_id, map_name in _parse_map_names_safe_file(info_path, id_offset=div * 1000).items():
                    names.setdefault(global_id, map_name)
        except (MarshalError, VxAceError, OSError, ValueError):
            continue
    return names


# ---------------------------------------------------------------------------
# 32-bit Ruby 1.9.2 值解码与扫描辅助
# ---------------------------------------------------------------------------


def _decode_ruby_fixnum(raw_u32: Any) -> int | None:
    if not _is_int_strict(raw_u32) or (raw_u32 & 1) != 1:
        return None
    signed = raw_u32 - 0x1_0000_0000 if raw_u32 >= 0x8000_0000 else raw_u32
    return signed >> 1


def _decode_ruby_number(slot: Any, raw_u32: Any) -> tuple[int | float | None, bool]:
    """解码 32 位 Ruby Fixnum 或堆上 `T_FLOAT`，返回 `(value, valid_tag)`。

    - 若为合法 Fixnum：返回 `(int_value, True)`
    - 若为合法 `T_FLOAT`（`flags & 0x1F == 0x04` 且有限浮点）：返回 `(float_value, True)`
    - 若为 `Qnil(4)`：返回 `(None, True)`
    - 其他无效值（损坏指针或非法类型）：返回 `(None, False)`
    """
    if not _is_int_strict(raw_u32):
        return None, False
    if (raw_u32 & 1) == 1:
        return _decode_ruby_fixnum(raw_u32), True
    if raw_u32 == _RUBY_QNIL:
        return None, True
    if (raw_u32 & 3) == 0 and raw_u32 >= 8:
        try:
            flags = slot.inspect(f"{raw_u32:#x}:u32")["value"]
            if not _is_int_strict(flags) or (flags & _RUBY_T_MASK) != _RUBY_T_FLOAT:
                return None, False
            fval = slot.inspect(f"{raw_u32 + 8:#x}:f64")["value"]
        except (ValueError, TypeError, RuntimeError):
            return None, False
        if isinstance(fval, float) and math.isfinite(fval):
            return fval, True
    return None, False


def _read_ruby_string(slot: Any, rstr_addr: Any, *, max_len: int = _MAX_RSTRING_READ_LEN) -> str | None:
    """经由 `slot.inspect` 只读解码 32 位 Ruby 1.9.2 嵌入或堆 `RString`。"""
    if not _is_int_strict(rstr_addr) or rstr_addr < 8 or (rstr_addr & 3) != 0:
        return None
    try:
        flags = slot.inspect(f"{rstr_addr:#x}:u32")["value"]
        if not _is_int_strict(flags) or (flags & _RUBY_T_MASK) != _RUBY_T_STRING:
            return None
        if (flags & _RUBY_FL_USER1) == 0:
            byte_len = (flags >> 14) & 0x1F
            if byte_len == 0:
                return ""
            if byte_len > max_len:
                return None
            raw_bytes = slot.inspect(f"{rstr_addr + 8:#x}:bytes:{byte_len}")["value"]
            return bytes(raw_bytes).decode("utf-8")
        byte_len = slot.inspect(f"{rstr_addr + 8:#x}:u32")["value"]
        if not _is_int_strict(byte_len) or byte_len < 0 or byte_len > max_len:
            return None
        if byte_len == 0:
            return ""
        buf_ptr = slot.inspect(f"{rstr_addr + 12:#x}:u32")["value"]
        if not _is_int_strict(buf_ptr) or buf_ptr <= 0:
            return None
        raw_bytes = slot.inspect(f"{buf_ptr:#x}:bytes:{byte_len}")["value"]
        return bytes(raw_bytes).decode("utf-8")
    except (ValueError, TypeError, RuntimeError, UnicodeDecodeError):
        return None


def _scan_struct_paginated(
    slot: Any,
    *,
    anchor: Mapping[str, Any],
    base_offset: int,
    fields: Sequence[Mapping[str, Any]],
    extract: Sequence[Mapping[str, Any]] = (),
    alignment: int = 4,
    writable_only: bool = True,
    max_results: int = 16,
    max_anchor_hits: int = _MAX_ANCHOR_HITS_PER_PAGE,
    max_pages: int = _MAX_SCAN_PAGES,
) -> list[dict[str, Any]]:
    """调用 `slot.scan_struct` 并在大进程触发锚点上限且尚未命中时安全分页续扫。"""
    collected: list[dict[str, Any]] = []
    seen_addrs: set[int] = set()
    start_address: int | None = None

    for _ in range(max_pages):
        remaining = max_results - len(collected)
        if remaining <= 0:
            break
        try:
            res = slot.scan_struct(
                anchor=anchor,
                base_offset=base_offset,
                fields=fields,
                extract=extract,
                pointer_size=4,
                alignment=alignment,
                writable_only=writable_only,
                max_results=remaining,
                max_anchor_hits=max_anchor_hits,
                start_address=start_address,
            )
        except Exception as exc:
            raise VxAceLiveError(f"Native struct scan failed: {exc}") from exc

        for cand in res.get("candidates", ()):
            addr = cand.get("address")
            if addr is not None and addr not in seen_addrs:
                seen_addrs.add(addr)
                collected.append(cand)

        if collected or not res.get("truncated"):
            break

        next_addr = res.get("next_address")
        if not _is_int_strict(next_addr) or next_addr <= 0:
            break
        if start_address is not None and next_addr <= start_address:
            break
        start_address = next_addr

    return collected


def _ivar_index(ivars: Mapping[str, Any], name: str, default: int | None = None) -> int | None:
    raw = ivars.get(name)
    if _is_int_strict(raw) and raw >= 0:
        return raw
    return default


# ---------------------------------------------------------------------------
# 公开导出函数：进程发现与存档 ivar 布局推导
# ---------------------------------------------------------------------------


def find_vxace_processes(
    *,
    backend: Any | None = None,
    names: Iterable[str] = ("game.exe",),
) -> list[dict[str, Any]]:
    """经由 `jizaihou` 内存后端列举候选 RPG Maker VX Ace（`Game.exe`）进程。"""
    if isinstance(names, (str, bytes, bytearray)):
        raise ValueError("names must be an iterable of process name strings, not a bare string")
    normalized_targets: set[str] = set()
    for raw_name in names:
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(f"Each target process name must be a non-empty string, got {raw_name!r}")
        normalized_targets.add(ntpath.basename(raw_name.strip()).casefold())
    if not normalized_targets:
        raise ValueError("names must contain at least one process name")

    if backend is None:
        backend_cls = _import_win32_backend()
        try:
            backend = backend_cls()
        except Exception as exc:
            raise VxAceLiveError(f"Failed to initialize Win32ProcessMemoryBackend: {exc}") from exc

    try:
        processes = backend.list_processes()
    except Exception as exc:
        raise VxAceLiveError(f"Failed to list processes via backend: {exc}") from exc

    matches: list[dict[str, Any]] = []
    for proc in processes:
        proc_pid = getattr(proc, "pid", None)
        proc_name = str(getattr(proc, "name", "") or "")
        proc_exe = str(getattr(proc, "exe_path", "") or "")
        if not _is_int_strict(proc_pid) or proc_pid <= 0:
            continue
        candidate_name = ntpath.basename(proc_name).casefold() if proc_name else ntpath.basename(proc_exe).casefold()
        if candidate_name in normalized_targets:
            entry: dict[str, Any] = {
                "pid": proc_pid,
                "name": proc_name or ntpath.basename(proc_exe),
                "exe_path": proc_exe,
            }
            if proc_exe:
                dir_info = resolve_readonly_game_dir(proc_exe)
                if dir_info is not None:
                    entry["game_dir"] = dir_info["game_dir"]
                    entry["resolved_game_dir"] = dir_info["resolved_game_dir"]
                    entry["via_symlink_wrapper"] = dir_info["via_symlink_wrapper"]
            matches.append(entry)

    matches.sort(key=lambda item: item["pid"])
    return matches


def resolve_process_game_dir(
    pid: int,
    *,
    backend: Any | None = None,
) -> dict[str, Any] | None:
    """按 PID 只读查询目标进程镜像路径并安全解析其 VX Ace 真实游戏根目录（含 MTool 联接包装）。"""
    valid_pid = _validate_pid(pid)
    if backend is None:
        backend_cls = _import_win32_backend()
        try:
            backend = backend_cls()
        except Exception as exc:
            raise VxAceLiveError(f"Failed to initialize Win32ProcessMemoryBackend: {exc}") from exc

    try:
        processes = backend.list_processes()
    except Exception as exc:
        raise VxAceLiveError(f"Failed to list processes via backend: {exc}") from exc

    for proc in processes:
        if getattr(proc, "pid", None) == valid_pid:
            proc_exe = str(getattr(proc, "exe_path", "") or "")
            if not proc_exe:
                return None
            return resolve_readonly_game_dir(proc_exe)
    return None


def derive_ivar_layout(game_dir: str | Path | None) -> dict[str, Any]:
    """从游戏目录最新可解析存档推导 32 位 Ruby 实例变量槽位布局，无存档时回退标准 RGSS3 默认值。"""
    if game_dir is None:
        return _default_layout(None)

    resolved_game_dir = _resolve_safe_game_dir(game_dir)
    save_candidates = _collect_save_candidates(resolved_game_dir)
    if not save_candidates:
        return _default_layout(resolved_game_dir)

    for _, _, save_path in save_candidates:
        try:
            chunks = parse_all_chunks(save_path.read_bytes())
        except (MarshalError, OSError, ValueError):
            continue

        located = _locate_contents_chunk(chunks)
        if located is None:
            continue
        contents_hash, sr = located

        map_obj = _strip_wrappers(_hash_lookup_key(contents_hash, "map", sr), sr)
        player_obj = _strip_wrappers(_hash_lookup_key(contents_hash, "player", sr), sr)
        party_obj = _strip_wrappers(_hash_lookup_key(contents_hash, "party", sr), sr)

        has_map = isinstance(map_obj, tuple) and bool(map_obj) and map_obj[0] == "OBJ"
        has_player = isinstance(player_obj, tuple) and bool(player_obj) and player_obj[0] == "OBJ"
        has_party = isinstance(party_obj, tuple) and bool(party_obj) and party_obj[0] == "OBJ"
        if not (has_map or has_player or has_party):
            continue

        layout = _default_layout(resolved_game_dir)
        layout["source"] = "save"
        layout["save_file"] = str(save_path)
        layout["save_name"] = save_path.name

        if has_map:
            map_dict: dict[str, Any] = map_obj[2]
            layout["game_map"] = {
                "numiv": len(map_dict),
                "ivars": {k: idx for idx, k in enumerate(map_dict.keys())},
            }

        if has_player:
            player_dict: dict[str, Any] = player_obj[2]
            layout["game_player"] = {
                "numiv": len(player_dict),
                "ivars": {k: idx for idx, k in enumerate(player_dict.keys())},
            }
            char_hint = unwrap_str(player_dict.get("@character_name"), sr)[0]
            if isinstance(char_hint, str) and char_hint:
                layout["character_name_hint"] = char_hint

        if has_party:
            party_dict: dict[str, Any] = party_obj[2]
            party_ivars = {k: idx for idx, k in enumerate(party_dict.keys())}
            container_type_tags: dict[str, int] = {}
            for cname in _PARTY_CONTAINER_IVARS:
                if cname in party_dict:
                    inner = _strip_wrappers(party_dict[cname], sr)
                    if isinstance(inner, tuple) and inner:
                        ruby_tag = _AST_TAG_TO_RUBY_TYPE.get(inner[0])
                        if ruby_tag is not None:
                            container_type_tags[cname] = ruby_tag
            layout["game_party"] = {
                "numiv": len(party_dict),
                "ivars": party_ivars,
                "container_type_tags": container_type_tags,
            }

        return layout

    return _default_layout(resolved_game_dir)


# ---------------------------------------------------------------------------
# 核心只读实时探针类：VxAceLiveProbe
# ---------------------------------------------------------------------------


class VxAceLiveProbe:
    """运行中 RPG Maker VX Ace（32-bit RGSS3）进程只读实时探针。"""

    def __init__(
        self,
        pid: int,
        *,
        game_dir: str | Path | None = None,
        backend: Any | None = None,
        slot: Any | None = None,
        app_name: str = "vxace_live",
    ) -> None:
        self._pid: int = _validate_pid(pid)
        if not isinstance(app_name, str) or not app_name.strip():
            raise ValueError("app_name must be a non-empty string")
        self._app_name: str = app_name.strip()
        self._closed: bool = False
        self._owns_slot: bool = False
        self._slot: Any = None

        self._game_dir: Path | None = (
            _resolve_safe_game_dir(game_dir) if game_dir is not None else None
        )
        self._layout: dict[str, Any] = derive_ivar_layout(self._game_dir)
        self._map_names: dict[int, str] = (
            _load_map_names_safe(self._game_dir) if self._game_dir is not None else {}
        )

        if slot is not None:
            for required_attr in ("scan_struct", "scan_first", "inspect"):
                if not callable(getattr(slot, required_attr, None)):
                    raise TypeError(f"External slot must provide callable '{required_attr}'")
            slot_pid = getattr(slot, "pid", None)
            if slot_pid is not None and slot_pid != self._pid:
                raise ValueError(f"External slot pid ({slot_pid}) does not match pid ({self._pid})")
            self._slot = slot
            self._owns_slot = False
        else:
            slot_cls = _import_native_slot()
            slot_id = f"{self._app_name}:{self._pid}"
            try:
                self._slot = slot_cls(
                    slot_id,
                    self._pid,
                    backend=backend,
                    app_name=self._app_name,
                    inspect_only=True,
                    pointer_size=4,
                )
            except Exception as exc:
                raise VxAceLiveError(
                    f"Failed to attach read-only NativeProcessSlot to PID {self._pid}: {exc}"
                ) from exc
            self._owns_slot = True

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def game_dir(self) -> Path | None:
        return self._game_dir

    @property
    def app_name(self) -> str:
        return self._app_name

    @property
    def owns_slot(self) -> bool:
        return self._owns_slot

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def layout(self) -> dict[str, Any]:
        return self._layout

    @property
    def slot(self) -> Any:
        return self._slot

    def _ensure_open(self) -> None:
        if self._closed or self._slot is None:
            raise VxAceLiveError("VxAceLiveProbe is closed")

    def close(self) -> None:
        """幂等关闭探针；仅关闭由本实例自建的 `NativeProcessSlot`，外部注入槽位不受影响。"""
        if self._closed:
            return
        self._closed = True
        if self._owns_slot and self._slot is not None:
            self._slot.close()

    def __enter__(self) -> VxAceLiveProbe:
        self._ensure_open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 实时读取：Game_Map
    # ------------------------------------------------------------------

    def read_live_map(self) -> dict[str, Any]:
        """扫描运行中进程的 32 位 Ruby `Game_Map` 实例，返回当前地图 ID、视野偏移与图块集 ID。"""
        self._ensure_open()
        section = self._layout["game_map"]
        ivars: Mapping[str, Any] = section["ivars"]

        map_id_idx = _ivar_index(ivars, "@map_id", DEFAULT_GAME_MAP_IVARS["@map_id"])
        events_idx = _ivar_index(ivars, "@events", DEFAULT_GAME_MAP_IVARS["@events"])
        vehicles_idx = _ivar_index(ivars, "@vehicles", DEFAULT_GAME_MAP_IVARS["@vehicles"])
        display_x_idx = _ivar_index(ivars, "@display_x")
        display_y_idx = _ivar_index(ivars, "@display_y")
        tileset_id_idx = _ivar_index(ivars, "@tileset_id")

        assert map_id_idx is not None and events_idx is not None and vehicles_idx is not None
        min_numiv = max(map_id_idx, events_idx, vehicles_idx) + 1
        base_n = max(int(section.get("numiv", DEFAULT_GAME_MAP_NUMIV)), min_numiv)

        base_fields: list[dict[str, Any]] = [
            {
                "name": "flags",
                "offset": 0x00,
                "value_type": "u32",
                "mask": _RUBY_ROBJECT_HEAP_MASK,
                "masked_eq": _RUBY_ROBJECT_HEAP_EXPECTED,
            },
            {
                "name": "ivptr",
                "offset": 0x0C,
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "klass",
                "offset": 0x04,
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "klass_flags",
                "offsets": [0x04, 0x00],
                "value_type": "u32",
                "mask": _RUBY_T_MASK,
                "masked_eq": _RUBY_T_CLASS,
            },
            {
                "name": "map_id",
                "offsets": [0x0C, map_id_idx * 4],
                "value_type": "ruby_fixnum",
                "min": _MAP_ID_MIN,
                "max": _MAP_ID_MAX,
            },
            {
                "name": "events_ptr",
                "offsets": [0x0C, events_idx * 4],
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "events_flags",
                "offsets": [0x0C, events_idx * 4, 0x00],
                "value_type": "u32",
                "mask": _RUBY_T_MASK,
                "masked_eq": _RUBY_T_HASH,
            },
            {
                "name": "vehicles_ptr",
                "offsets": [0x0C, vehicles_idx * 4],
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "vehicles_flags",
                "offsets": [0x0C, vehicles_idx * 4, 0x00],
                "value_type": "u32",
                "mask": _RUBY_T_MASK,
                "masked_eq": _RUBY_T_ARRAY,
            },
        ]

        for n in _candidate_numivs(base_n, min_numiv=min_numiv):
            extract_rules: list[dict[str, Any]] = [
                {"name": "map_id", "offsets": [0x0C, map_id_idx * 4], "value_type": "ruby_fixnum"},
                {"name": "ivptr", "offset": 0x0C, "value_type": "ptr"},
            ]
            if display_x_idx is not None and display_x_idx < n:
                extract_rules.append(
                    {"name": "display_x_raw", "offsets": [0x0C, display_x_idx * 4], "value_type": "u32"}
                )
            if display_y_idx is not None and display_y_idx < n:
                extract_rules.append(
                    {"name": "display_y_raw", "offsets": [0x0C, display_y_idx * 4], "value_type": "u32"}
                )
            if tileset_id_idx is not None and tileset_id_idx < n:
                extract_rules.append(
                    {"name": "tileset_id_raw", "offsets": [0x0C, tileset_id_idx * 4], "value_type": "u32"}
                )

            raw_candidates = _scan_struct_paginated(
                self._slot,
                anchor={"mode": "exact", "value_type": "u32", "value": n},
                base_offset=-8,
                fields=base_fields,
                extract=extract_rules,
                alignment=4,
                writable_only=True,
                max_results=16,
            )
            if not raw_candidates:
                continue

            scored: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
            for cand in raw_candidates:
                f = cand.get("fields") or {}
                mid = f.get("map_id")
                if not _is_int_strict(mid):
                    continue

                dx: int | float | None = None
                dy: int | float | None = None
                if "display_x_raw" in f:
                    dx, dx_ok = _decode_ruby_number(self._slot, f["display_x_raw"])
                    if not dx_ok:
                        continue
                if "display_y_raw" in f:
                    dy, dy_ok = _decode_ruby_number(self._slot, f["display_y_raw"])
                    if not dy_ok:
                        continue

                tileset_id = _decode_ruby_fixnum(f.get("tileset_id_raw")) if "tileset_id_raw" in f else None
                if tileset_id is not None and not (1 <= tileset_id <= 9999):
                    tileset_id = None

                map_name = self._map_names.get(mid, "")
                obj_addr = cand["address"]
                ivptr_addr = f.get("ivptr")
                sane_display = (
                    dx is not None
                    and dy is not None
                    and -1000.0 <= float(dx) <= 10000.0
                    and -1000.0 <= float(dy) <= 10000.0
                )
                score = (
                    1 if (self._map_names and mid in self._map_names) else 0,
                    1 if sane_display else 0,
                    1 if (dx is not None and dy is not None) else 0,
                    1 if tileset_id is not None else 0,
                )
                scored.append(
                    (
                        score,
                        {
                            "found": True,
                            "map_id": mid,
                            "map_name": map_name,
                            "display_x": dx,
                            "display_y": dy,
                            "tileset_id": tileset_id,
                            "numiv": n,
                            "object_address": obj_addr,
                            "object_address_hex": f"{obj_addr:#x}",
                            "ivptr_address": ivptr_addr,
                            "ivptr_address_hex": f"{ivptr_addr:#x}" if _is_int_strict(ivptr_addr) else None,
                        },
                    )
                )

            if scored:
                scored.sort(key=lambda pair: pair[0], reverse=True)
                best = scored[0][1]
                best["candidates_count"] = len(scored)
                return best

        return {
            "found": False,
            "map_id": None,
            "map_name": "",
            "display_x": None,
            "display_y": None,
            "tileset_id": None,
            "numiv": None,
            "object_address": None,
            "object_address_hex": None,
            "ivptr_address": None,
            "ivptr_address_hex": None,
            "candidates_count": 0,
        }

    # ------------------------------------------------------------------
    # 实时读取：Game_Player（路径 A -> 路径 B -> 路径 C）
    # ------------------------------------------------------------------

    @staticmethod
    def _display_reference(
        map_snapshot: Mapping[str, Any] | None,
    ) -> tuple[float, float] | None:
        if not isinstance(map_snapshot, Mapping):
            return None
        dx = map_snapshot.get("display_x")
        dy = map_snapshot.get("display_y")
        if (
            type(dx) in (int, float)
            and type(dy) in (int, float)
            and math.isfinite(dx)
            and math.isfinite(dy)
        ):
            return (float(dx) + 9.5, float(dy) + 7.0)
        return None

    def _select_best_player_record(
        self,
        records: list[dict[str, Any]],
        display_ref: tuple[float, float] | None,
    ) -> dict[str, Any]:
        def _rank_key(rec: dict[str, Any]) -> tuple[int, int, int, float]:
            valid_dir = 1 if rec.get("direction") in _VALID_DIRECTIONS else 0
            ms = rec.get("move_speed")
            valid_ms = 1 if (_is_int_strict(ms) and _MOVE_SPEED_MIN <= ms <= _MOVE_SPEED_MAX) else 0
            has_char = 1 if rec.get("character_name") else 0
            if display_ref is not None and _is_int_strict(rec.get("x")) and _is_int_strict(rec.get("y")):
                dist = abs(rec["x"] - display_ref[0]) + abs(rec["y"] - display_ref[1])
                neg_dist = -dist
            else:
                neg_dist = 0.0
            return (valid_dir, valid_ms, has_char, neg_dist)

        records.sort(key=_rank_key, reverse=True)
        best = records[0]
        best["candidates_count"] = len(records)
        return best

    def _scan_player_by_rstring_addr(
        self,
        rstr_addr: int,
        *,
        effective_char_name: str,
        id_idx: int,
        x_idx: int,
        y_idx: int,
        tile_idx: int,
        char_idx: int,
        opacity_idx: int,
        direction_idx: int | None,
        move_speed_idx: int | None,
        display_ref: tuple[float, float] | None,
    ) -> dict[str, Any] | None:
        fields: list[dict[str, Any]] = [
            {"name": "id", "offset": id_idx * 4, "value_type": "ruby_fixnum", "eq": 0},
            {
                "name": "x",
                "offset": x_idx * 4,
                "value_type": "ruby_fixnum",
                "min": _PLAYER_COORD_MIN,
                "max": _PLAYER_COORD_MAX,
            },
            {
                "name": "y",
                "offset": y_idx * 4,
                "value_type": "ruby_fixnum",
                "min": _PLAYER_COORD_MIN,
                "max": _PLAYER_COORD_MAX,
            },
            {"name": "tile_id", "offset": tile_idx * 4, "value_type": "ruby_fixnum", "eq": 0},
            {"name": "opacity", "offset": opacity_idx * 4, "value_type": "ruby_fixnum", "eq": 255},
        ]
        extract_rules: list[dict[str, Any]] = [
            {"name": "x", "offset": x_idx * 4, "value_type": "ruby_fixnum"},
            {"name": "y", "offset": y_idx * 4, "value_type": "ruby_fixnum"},
        ]
        if direction_idx is not None:
            extract_rules.append(
                {"name": "direction_raw", "offset": direction_idx * 4, "value_type": "u32"}
            )
        if move_speed_idx is not None:
            extract_rules.append(
                {"name": "move_speed_raw", "offset": move_speed_idx * 4, "value_type": "u32"}
            )

        raw_candidates = _scan_struct_paginated(
            self._slot,
            anchor={"mode": "exact", "value_type": "u32", "value": rstr_addr},
            base_offset=-char_idx * 4,
            fields=fields,
            extract=extract_rules,
            alignment=4,
            writable_only=True,
            max_results=16,
        )
        if not raw_candidates:
            return None

        records: list[dict[str, Any]] = []
        for cand in raw_candidates:
            f = cand.get("fields") or {}
            px = f.get("x")
            py = f.get("y")
            if not (_is_int_strict(px) and _is_int_strict(py)):
                continue
            direction = _decode_ruby_fixnum(f.get("direction_raw"))
            move_speed = _decode_ruby_fixnum(f.get("move_speed_raw"))
            ivptr_addr = cand["address"]
            records.append(
                {
                    "found": True,
                    "source": "live_player_memory",
                    "match_strategy": "character_name_anchor",
                    "x": px,
                    "y": py,
                    "direction": direction,
                    "move_speed": move_speed,
                    "character_name": effective_char_name,
                    "object_address": None,
                    "object_address_hex": None,
                    "ivptr_address": ivptr_addr,
                    "ivptr_address_hex": f"{ivptr_addr:#x}",
                    "rstring_address": rstr_addr,
                    "rstring_address_hex": f"{rstr_addr:#x}",
                }
            )

        if not records:
            return None
        return self._select_best_player_record(records, display_ref)

    def _read_player_path_a(
        self,
        effective_char_name: str,
        *,
        id_idx: int,
        x_idx: int,
        y_idx: int,
        tile_idx: int,
        char_idx: int,
        opacity_idx: int,
        direction_idx: int | None,
        move_speed_idx: int | None,
        display_ref: tuple[float, float] | None,
    ) -> dict[str, Any] | None:
        encoded = effective_char_name.encode("utf-8")
        byte_len = len(encoded)
        if not (1 <= byte_len <= 65536):
            return None

        try:
            text_res = self._slot.scan_first(
                mode="text",
                value=effective_char_name,
                value_type="utf8",
                writable_only=True,
                max_results=256,
            )
        except Exception as exc:
            raise VxAceLiveError(f"Failed to scan player character_name text: {exc}") from exc

        text_addrs: list[int] = [
            c["address"]
            for c in text_res.get("candidates", ())
            if _is_int_strict(c.get("address")) and c["address"] > 0
        ]
        if not text_addrs:
            return None

        # 阶段 A1：优先校验嵌入 RString（单次 inspect 微秒级，命中即止）
        embedded_rstrs: list[int] = []
        embedded_text_addrs: set[int] = set()
        seen_rstrs: set[int] = set()
        if byte_len <= 31:
            for addr in text_addrs:
                rstr_cand = addr - 8
                if rstr_cand < 8 or (rstr_cand & 3) != 0 or rstr_cand in seen_rstrs:
                    continue
                try:
                    flags = self._slot.inspect(f"{rstr_cand:#x}:u32")["value"]
                except (ValueError, TypeError, RuntimeError):
                    continue
                if (
                    _is_int_strict(flags)
                    and (flags & _RUBY_T_MASK) == _RUBY_T_STRING
                    and (flags & _RUBY_FL_USER1) == 0
                    and ((flags >> 14) & 0x1F) == byte_len
                ):
                    seen_rstrs.add(rstr_cand)
                    embedded_rstrs.append(rstr_cand)
                    embedded_text_addrs.add(addr)

        fallback_hits: list[dict[str, Any]] = []
        for rstr_addr in embedded_rstrs:
            hit = self._scan_player_by_rstring_addr(
                rstr_addr,
                effective_char_name=effective_char_name,
                id_idx=id_idx,
                x_idx=x_idx,
                y_idx=y_idx,
                tile_idx=tile_idx,
                char_idx=char_idx,
                opacity_idx=opacity_idx,
                direction_idx=direction_idx,
                move_speed_idx=move_speed_idx,
                display_ref=display_ref,
            )
            if hit is not None:
                if (
                    display_ref is None
                    or (
                        abs(hit["x"] - display_ref[0]) <= 15.0
                        and abs(hit["y"] - display_ref[1]) <= 12.0
                    )
                ):
                    return hit
                fallback_hits.append(hit)
        if fallback_hits:
            return self._select_best_player_record(fallback_hits, display_ref)

        # 阶段 A2：反查堆 RString（+0x0c 指向字符串缓冲区，flags 含 RSTRING_NOEMBED 且 +0x08 == byte_len）
        heap_fields: list[dict[str, Any]] = [
            {
                "name": "flags",
                "offset": 0x00,
                "value_type": "u32",
                "mask": _RUBY_RSTRING_HEAP_MASK,
                "masked_eq": _RUBY_RSTRING_HEAP_EXPECTED,
            },
            {"name": "len", "offset": 0x08, "value_type": "u32", "eq": byte_len},
        ]
        probed = 0
        for addr in text_addrs:
            if addr in embedded_text_addrs:
                continue
            if probed >= _MAX_HEAP_RSTRING_PROBES:
                break
            probed += 1
            heap_cands = _scan_struct_paginated(
                self._slot,
                anchor={"mode": "exact", "value_type": "u32", "value": addr},
                base_offset=-0x0C,
                fields=heap_fields,
                alignment=4,
                writable_only=True,
                max_results=16,
            )
            for hcand in heap_cands:
                rstr_addr = hcand.get("address")
                if not _is_int_strict(rstr_addr) or rstr_addr in seen_rstrs:
                    continue
                seen_rstrs.add(rstr_addr)
                hit = self._scan_player_by_rstring_addr(
                    rstr_addr,
                    effective_char_name=effective_char_name,
                    id_idx=id_idx,
                    x_idx=x_idx,
                    y_idx=y_idx,
                    tile_idx=tile_idx,
                    char_idx=char_idx,
                    opacity_idx=opacity_idx,
                    direction_idx=direction_idx,
                    move_speed_idx=move_speed_idx,
                    display_ref=display_ref,
                )
                if hit is not None:
                    return hit

        return None

    def _read_player_path_b(
        self,
        *,
        base_n: int,
        id_idx: int,
        x_idx: int,
        y_idx: int,
        tile_idx: int,
        char_idx: int | None,
        opacity_idx: int,
        direction_idx: int | None,
        move_speed_idx: int | None,
        display_ref: tuple[float, float] | None,
    ) -> dict[str, Any] | None:
        min_numiv = max(id_idx, x_idx, y_idx, tile_idx, opacity_idx) + 1
        effective_base = max(base_n, min_numiv)

        for n in _candidate_numivs(effective_base, min_numiv=min_numiv):
            fields: list[dict[str, Any]] = [
                {
                    "name": "flags",
                    "offset": 0x00,
                    "value_type": "u32",
                    "mask": _RUBY_ROBJECT_HEAP_MASK,
                    "masked_eq": _RUBY_ROBJECT_HEAP_EXPECTED,
                },
                {
                    "name": "ivptr",
                    "offset": 0x0C,
                    "value_type": "ptr",
                    "mask": 0x3,
                    "masked_eq": 0,
                    "non_null_ptr": True,
                    "readable_ptr": True,
                },
                {
                    "name": "klass",
                    "offset": 0x04,
                    "value_type": "ptr",
                    "mask": 0x3,
                    "masked_eq": 0,
                    "non_null_ptr": True,
                    "readable_ptr": True,
                },
                {
                    "name": "klass_flags",
                    "offsets": [0x04, 0x00],
                    "value_type": "u32",
                    "mask": _RUBY_T_MASK,
                    "masked_eq": _RUBY_T_CLASS,
                },
                {"name": "id", "offsets": [0x0C, id_idx * 4], "value_type": "ruby_fixnum", "eq": 0},
                {
                    "name": "x",
                    "offsets": [0x0C, x_idx * 4],
                    "value_type": "ruby_fixnum",
                    "min": _PLAYER_COORD_MIN,
                    "max": _PLAYER_COORD_MAX,
                },
                {
                    "name": "y",
                    "offsets": [0x0C, y_idx * 4],
                    "value_type": "ruby_fixnum",
                    "min": _PLAYER_COORD_MIN,
                    "max": _PLAYER_COORD_MAX,
                },
                {"name": "tile_id", "offsets": [0x0C, tile_idx * 4], "value_type": "ruby_fixnum", "eq": 0},
                {"name": "opacity", "offsets": [0x0C, opacity_idx * 4], "value_type": "ruby_fixnum", "eq": 255},
            ]
            extract_rules: list[dict[str, Any]] = [
                {"name": "x", "offsets": [0x0C, x_idx * 4], "value_type": "ruby_fixnum"},
                {"name": "y", "offsets": [0x0C, y_idx * 4], "value_type": "ruby_fixnum"},
                {"name": "ivptr", "offset": 0x0C, "value_type": "ptr"},
            ]
            if direction_idx is not None and direction_idx < n:
                fields.append(
                    {
                        "name": "direction",
                        "offsets": [0x0C, direction_idx * 4],
                        "value_type": "ruby_fixnum",
                        "in": list(_VALID_DIRECTIONS),
                    }
                )
                extract_rules.append(
                    {"name": "direction", "offsets": [0x0C, direction_idx * 4], "value_type": "ruby_fixnum"}
                )
            if move_speed_idx is not None and move_speed_idx < n:
                fields.append(
                    {
                        "name": "move_speed",
                        "offsets": [0x0C, move_speed_idx * 4],
                        "value_type": "ruby_fixnum",
                        "min": _MOVE_SPEED_MIN,
                        "max": _MOVE_SPEED_MAX,
                    }
                )
                extract_rules.append(
                    {"name": "move_speed", "offsets": [0x0C, move_speed_idx * 4], "value_type": "ruby_fixnum"}
                )
            if char_idx is not None and char_idx < n:
                extract_rules.append(
                    {"name": "char_ptr", "offsets": [0x0C, char_idx * 4], "value_type": "u32"}
                )

            raw_candidates = _scan_struct_paginated(
                self._slot,
                anchor={"mode": "exact", "value_type": "u32", "value": n},
                base_offset=-8,
                fields=fields,
                extract=extract_rules,
                alignment=4,
                writable_only=True,
                max_results=16,
            )
            if not raw_candidates:
                continue

            records: list[dict[str, Any]] = []
            for cand in raw_candidates:
                f = cand.get("fields") or {}
                px = f.get("x")
                py = f.get("y")
                if not (_is_int_strict(px) and _is_int_strict(py)):
                    continue
                char_name_val = _read_ruby_string(self._slot, f.get("char_ptr")) or ""
                obj_addr = cand["address"]
                ivptr_addr = f.get("ivptr")
                records.append(
                    {
                        "found": True,
                        "source": "live_player_memory",
                        "match_strategy": "robject_numiv_scan",
                        "x": px,
                        "y": py,
                        "direction": f.get("direction"),
                        "move_speed": f.get("move_speed"),
                        "character_name": char_name_val,
                        "numiv": n,
                        "object_address": obj_addr,
                        "object_address_hex": f"{obj_addr:#x}",
                        "ivptr_address": ivptr_addr,
                        "ivptr_address_hex": f"{ivptr_addr:#x}" if _is_int_strict(ivptr_addr) else None,
                    }
                )

            if records:
                return self._select_best_player_record(records, display_ref)

        return None

    def read_live_player(
        self,
        *,
        map_snapshot: Mapping[str, Any] | None = None,
        character_name: str | None = None,
    ) -> dict[str, Any]:
        """定位运行中 `Game_Player` 实时坐标与朝向（路径 A 字符名锚点 → 路径 B `RObject` 扫描 → 路径 C 视野估算）。"""
        self._ensure_open()
        if character_name is not None and not isinstance(character_name, str):
            raise ValueError(f"character_name must be str or None, got {type(character_name).__name__}")
        if map_snapshot is not None and not isinstance(map_snapshot, Mapping):
            raise ValueError(f"map_snapshot must be a mapping or None, got {type(map_snapshot).__name__}")

        section = self._layout["game_player"]
        ivars: Mapping[str, Any] = section["ivars"]
        id_idx = _ivar_index(ivars, "@id", DEFAULT_GAME_PLAYER_IVARS["@id"])
        x_idx = _ivar_index(ivars, "@x", DEFAULT_GAME_PLAYER_IVARS["@x"])
        y_idx = _ivar_index(ivars, "@y", DEFAULT_GAME_PLAYER_IVARS["@y"])
        tile_idx = _ivar_index(ivars, "@tile_id", DEFAULT_GAME_PLAYER_IVARS["@tile_id"])
        char_idx = _ivar_index(ivars, "@character_name")
        move_speed_idx = _ivar_index(ivars, "@move_speed")
        opacity_idx = _ivar_index(ivars, "@opacity", DEFAULT_GAME_PLAYER_IVARS["@opacity"])
        direction_idx = _ivar_index(ivars, "@direction")
        assert (
            id_idx is not None
            and x_idx is not None
            and y_idx is not None
            and tile_idx is not None
            and opacity_idx is not None
        )

        effective_char_name = (
            character_name
            if character_name is not None
            else (self._layout.get("character_name_hint") or "")
        )
        display_ref = self._display_reference(map_snapshot)

        # 路径 A：通过已知 character_name 定位 RString，再反查 Game_Player ivptr 数组
        if effective_char_name and char_idx is not None:
            hit_a = self._read_player_path_a(
                effective_char_name,
                id_idx=id_idx,
                x_idx=x_idx,
                y_idx=y_idx,
                tile_idx=tile_idx,
                char_idx=char_idx,
                opacity_idx=opacity_idx,
                direction_idx=direction_idx,
                move_speed_idx=move_speed_idx,
                display_ref=display_ref,
            )
            if hit_a is not None:
                return hit_a

        # 路径 B：按 Game_Player RObject.numiv 候选逐个精确扫描
        hit_b = self._read_player_path_b(
            base_n=int(section.get("numiv", DEFAULT_GAME_PLAYER_NUMIV)),
            id_idx=id_idx,
            x_idx=x_idx,
            y_idx=y_idx,
            tile_idx=tile_idx,
            char_idx=char_idx,
            opacity_idx=opacity_idx,
            direction_idx=direction_idx,
            move_speed_idx=move_speed_idx,
            display_ref=display_ref,
        )
        if hit_b is not None:
            return hit_b

        # 路径 C：兜底依据 Game_Map 视野偏移按 RGSS3 默认 640×480 视野中心估算
        if display_ref is not None and map_snapshot is not None:
            est_x = int(round(display_ref[0]))
            est_y = int(round(display_ref[1]))
            return {
                "found": True,
                "source": "display_estimate",
                "match_strategy": "display_estimate",
                "x": est_x,
                "y": est_y,
                "direction": None,
                "move_speed": None,
                "character_name": effective_char_name,
                "object_address": None,
                "object_address_hex": None,
                "ivptr_address": None,
                "ivptr_address_hex": None,
                "estimated_from_display": {
                    "display_x": map_snapshot.get("display_x"),
                    "display_y": map_snapshot.get("display_y"),
                },
                "candidates_count": 0,
            }

        return {
            "found": False,
            "source": "unavailable",
            "match_strategy": "none",
            "x": None,
            "y": None,
            "direction": None,
            "move_speed": None,
            "character_name": effective_char_name,
            "object_address": None,
            "object_address_hex": None,
            "ivptr_address": None,
            "ivptr_address_hex": None,
            "candidates_count": 0,
        }

    # ------------------------------------------------------------------
    # 实时读取：Game_Party
    # ------------------------------------------------------------------

    def _scan_party_candidates(
        self,
        *,
        candidate_numivs: tuple[int, ...],
        in_battle_idx: int,
        gold_idx: int,
        steps_idx: int,
        ivars: Mapping[str, Any],
        container_type_tags: Mapping[str, int],
    ) -> dict[str, Any] | None:
        base_fields: list[dict[str, Any]] = [
            {
                "name": "flags",
                "offset": 0x00,
                "value_type": "u32",
                "mask": _RUBY_ROBJECT_HEAP_MASK,
                "masked_eq": _RUBY_ROBJECT_HEAP_EXPECTED,
            },
            {
                "name": "ivptr",
                "offset": 0x0C,
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "klass",
                "offset": 0x04,
                "value_type": "ptr",
                "mask": 0x3,
                "masked_eq": 0,
                "non_null_ptr": True,
                "readable_ptr": True,
            },
            {
                "name": "klass_flags",
                "offsets": [0x04, 0x00],
                "value_type": "u32",
                "mask": _RUBY_T_MASK,
                "masked_eq": _RUBY_T_CLASS,
            },
            {
                "name": "in_battle",
                "offsets": [0x0C, in_battle_idx * 4],
                "value_type": "u32",
                "in": [_RUBY_QFALSE, _RUBY_QTRUE],
            },
            {
                "name": "gold",
                "offsets": [0x0C, gold_idx * 4],
                "value_type": "ruby_fixnum",
                "min": 0,
                "max": _PARTY_NUM_MAX,
            },
            {
                "name": "steps",
                "offsets": [0x0C, steps_idx * 4],
                "value_type": "ruby_fixnum",
                "min": 0,
                "max": _PARTY_NUM_MAX,
            },
        ]
        extract_rules: list[dict[str, Any]] = [
            {"name": "in_battle_raw", "offsets": [0x0C, in_battle_idx * 4], "value_type": "u32"},
            {"name": "gold", "offsets": [0x0C, gold_idx * 4], "value_type": "ruby_fixnum"},
            {"name": "steps", "offsets": [0x0C, steps_idx * 4], "value_type": "ruby_fixnum"},
            {"name": "ivptr", "offset": 0x0C, "value_type": "ptr"},
        ]

        for n in candidate_numivs:
            fields = list(base_fields)
            for cname, ruby_tag in container_type_tags.items():
                c_idx = _ivar_index(ivars, cname)
                if c_idx is not None and c_idx < n:
                    fields.append(
                        {
                            "name": f"{cname}_ptr",
                            "offsets": [0x0C, c_idx * 4],
                            "value_type": "ptr",
                            "mask": 0x3,
                            "masked_eq": 0,
                            "non_null_ptr": True,
                            "readable_ptr": True,
                        }
                    )
                    fields.append(
                        {
                            "name": f"{cname}_flags",
                            "offsets": [0x0C, c_idx * 4, 0x00],
                            "value_type": "u32",
                            "mask": _RUBY_T_MASK,
                            "masked_eq": ruby_tag,
                        }
                    )

            raw_candidates = _scan_struct_paginated(
                self._slot,
                anchor={"mode": "exact", "value_type": "u32", "value": n},
                base_offset=-8,
                fields=fields,
                extract=extract_rules,
                alignment=4,
                writable_only=True,
                max_results=16,
            )
            if not raw_candidates:
                continue

            valid: list[dict[str, Any]] = []
            for cand in raw_candidates:
                f = cand.get("fields") or {}
                gold = f.get("gold")
                steps = f.get("steps")
                in_battle_raw = f.get("in_battle_raw")
                if not (_is_int_strict(gold) and _is_int_strict(steps) and in_battle_raw in (_RUBY_QFALSE, _RUBY_QTRUE)):
                    continue
                obj_addr = cand["address"]
                ivptr_addr = f.get("ivptr")
                valid.append(
                    {
                        "found": True,
                        "gold": gold,
                        "steps": steps,
                        "in_battle": in_battle_raw == _RUBY_QTRUE,
                        "numiv": n,
                        "object_address": obj_addr,
                        "object_address_hex": f"{obj_addr:#x}",
                        "ivptr_address": ivptr_addr,
                        "ivptr_address_hex": f"{ivptr_addr:#x}" if _is_int_strict(ivptr_addr) else None,
                    }
                )

            if valid:
                best = valid[0]
                best["candidates_count"] = len(valid)
                return best

        return None

    def read_live_party(self) -> dict[str, Any]:
        """扫描运行中进程的 32 位 Ruby `Game_Party` 实例，返回金币、步数与战斗状态。"""
        self._ensure_open()
        section = self._layout["game_party"]
        ivars: Mapping[str, Any] = section["ivars"]
        container_type_tags: Mapping[str, int] = section.get("container_type_tags") or {}

        in_battle_idx = _ivar_index(ivars, "@in_battle", DEFAULT_GAME_PARTY_IVARS["@in_battle"])
        gold_idx = _ivar_index(ivars, "@gold", DEFAULT_GAME_PARTY_IVARS["@gold"])
        steps_idx = _ivar_index(ivars, "@steps", DEFAULT_GAME_PARTY_IVARS["@steps"])
        assert in_battle_idx is not None and gold_idx is not None and steps_idx is not None

        min_numiv = max(in_battle_idx, gold_idx, steps_idx) + 1
        base_n = max(int(section.get("numiv", DEFAULT_GAME_PARTY_NUMIV)), min_numiv)
        candidate_numivs = _candidate_numivs(base_n, min_numiv=min_numiv)

        # 若存档提供了背包/队伍容器类型锚点，先按高置信度规则精准匹配，未命中再退回核心字段扫描
        if container_type_tags:
            strict_hit = self._scan_party_candidates(
                candidate_numivs=candidate_numivs,
                in_battle_idx=in_battle_idx,
                gold_idx=gold_idx,
                steps_idx=steps_idx,
                ivars=ivars,
                container_type_tags=container_type_tags,
            )
            if strict_hit is not None:
                return strict_hit

        core_hit = self._scan_party_candidates(
            candidate_numivs=candidate_numivs,
            in_battle_idx=in_battle_idx,
            gold_idx=gold_idx,
            steps_idx=steps_idx,
            ivars=ivars,
            container_type_tags={},
        )
        if core_hit is not None:
            return core_hit

        return {
            "found": False,
            "gold": None,
            "steps": None,
            "in_battle": None,
            "numiv": None,
            "object_address": None,
            "object_address_hex": None,
            "ivptr_address": None,
            "ivptr_address_hex": None,
            "candidates_count": 0,
        }

    # ------------------------------------------------------------------
    # 聚合实时快照与可选地图推进路线
    # ------------------------------------------------------------------

    def get_overview(
        self,
        *,
        include_route: bool = False,
        goal: tuple[int, int] | None = None,
        max_transfer_routes: int = 16,
    ) -> dict[str, Any]:
        """聚合实时地图、玩家、队伍状态，并在 `include_route=True` 时联动 `vxace_map` 计算推进路线。"""
        self._ensure_open()
        if type(include_route) is not bool:
            raise ValueError(f"include_route must be a bool, got {include_route!r}")
        if not _is_int_strict(max_transfer_routes) or max_transfer_routes < 0:
            raise ValueError(
                f"max_transfer_routes must be a non-negative int, got {max_transfer_routes!r}"
            )
        valid_goal = _validate_goal(goal) if goal is not None else None

        map_info = self.read_live_map()
        player_info = self.read_live_player(map_snapshot=map_info)
        party_info = self.read_live_party()

        route_info: dict[str, Any] | None = None
        route_error: str | None = None
        if include_route and self._game_dir is not None:
            mid = map_info.get("map_id")
            px = player_info.get("x")
            py = player_info.get("y")
            if (
                map_info.get("found")
                and player_info.get("found")
                and _is_int_strict(mid)
                and _is_int_strict(px)
                and _is_int_strict(py)
            ):
                try:
                    route_info = analyze_map_routes(
                        self._game_dir,
                        mid,
                        (px, py),
                        goal=valid_goal,
                        max_transfer_routes=max_transfer_routes,
                    )
                except (FileNotFoundError, VxAceError, OSError) as exc:
                    route_error = str(exc)

        result: dict[str, Any] = {
            "engine": "vxace",
            "mode": "live_native",
            "pid": self._pid,
            "game_dir": str(self._game_dir) if self._game_dir is not None else None,
            "layout_source": self._layout.get("source", "default"),
            "map": map_info,
            "player": player_info,
            "party": party_info,
            "route": route_info,
        }
        if route_error is not None:
            result["route_error"] = route_error
        return result


__all__ = [
    "DEFAULT_GAME_MAP_IVARS",
    "DEFAULT_GAME_MAP_NUMIV",
    "DEFAULT_GAME_PARTY_IVARS",
    "DEFAULT_GAME_PARTY_NUMIV",
    "DEFAULT_GAME_PLAYER_IVARS",
    "DEFAULT_GAME_PLAYER_NUMIV",
    "VxAceLiveError",
    "VxAceLiveProbe",
    "derive_ivar_layout",
    "find_vxace_processes",
    "resolve_process_game_dir",
    "resolve_readonly_game_dir",
]
