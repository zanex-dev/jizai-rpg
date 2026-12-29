"""RPG Maker VX Ace（RGSS3 / `.rvdata2`）纯标准库数据库与存档无损读写引擎。

支持：
- 标准 VX Ace 存档（双 chunk header + contents 及单 chunk 兼容）
- 标准 `Hash` 背包与扩展魔改 `USERCLASS Item_List` / `Item_Data{@item_number}` 背包
- `Array` 与 `Hash` 两种形态的开关/变量读写与安全扩容
- `LINK` 引用解析、去重与共享安全校验
- 写盘前强制全量 Marshal 回读校验、`_versions/` 自动留底与 `os.replace` 原子落盘
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import Any

from .marshal48 import (
    MarshalError,
    MarshalReader,
    apply_byte_patches,
    build_str_patch,
    encode_bool,
    encode_fixnum,
    encode_float_payload,
    encode_marshal_long,
    is_nil_node,
    node_span,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_int,
    unwrap_scalar,
    unwrap_str,
)


class VxAceError(RuntimeError):
    """RPG Maker VX Ace 数据库/存档结构与无损写回错误。"""


VXACE_SOUND_LABELS: dict[int, str] = {
    0: "Cursor",
    1: "OK",
    2: "Cancel",
    3: "Buzzer",
    4: "Equip",
    5: "Save",
    6: "Load",
    7: "Battle Start",
    8: "Escape",
    9: "Enemy Attack",
    10: "Enemy Damage",
    11: "Enemy Collapse",
    12: "Boss Collapse 1",
    13: "Boss Collapse 2",
    14: "Actor Damage",
    15: "Actor Collapse",
    16: "Recovery",
    17: "Miss",
    18: "Evasion",
    19: "Magic Evasion",
    20: "Magic Reflection",
    21: "Shop",
    22: "Use Item",
    23: "Use Skill",
}

_ALLOWED_MUTATE_KEYS: frozenset[str] = frozenset(
    {
        "gold",
        "move_speed",
        "through",
        "encounter_disabled",
        "save_disabled",
        "menu_disabled",
        "formation_disabled",
        "teleport",
        "switches",
        "variables",
        "actors",
        "inventory",
    }
)

_SYSTEM_BOOL_FLAGS: tuple[str, ...] = (
    "encounter_disabled",
    "save_disabled",
    "menu_disabled",
    "formation_disabled",
)

_INVENTORY_KINDS: frozenset[str] = frozenset({"items", "weapons", "armors"})
_SCALAR_SAFE_TAGS: frozenset[str] = frozenset({"NIL", "BOOL", "INT"})
_DATAEX_AUTO_SYNC_LIMIT_BYTES: int = 16 * 1024 * 1024

# 32 位 RGSS3 (Ruby 1.9.2) Fixnum 为 31 位有符号整数：[-2**30, 2**30 - 1]
_RGSS3_FIXNUM_MIN: int = -(1 << 30)
_RGSS3_FIXNUM_MAX: int = (1 << 30) - 1
_VXACE_MAX_GOLD: int = 999_999_999
_VXACE_MAX_HP_MP: int = 99_999_999
_VXACE_MAX_LEVEL: int = 9_999
_VXACE_MAX_ITEM_COUNT: int = 999_999
_VXACE_MAX_ITEM_ID: int = 100_000
_MAX_SWITCH_VAR_ID: int = 100_000
_MAX_SWITCH_VAR_BATCH: int = 500
_VALID_TRANSFER_DIRECTIONS: frozenset[int] = frozenset({0, 2, 4, 6, 8})
_REQUIRED_TRANSFER_IVARS: tuple[str, ...] = ("@transferring", "@new_map_id", "@new_x", "@new_y")


def _validate_single_rvdata2_name(name: str, *, field: str = "save_name") -> str:
    """严格校验单段 `.rvdata2` 文件名，彻底阻断路径穿越与多段路径注入。"""
    if not isinstance(name, str) or not name:
        raise ValueError(f"{field} must be a non-empty string")
    if name.strip() != name:
        raise ValueError(f"{field} must not have leading or trailing whitespace: {name!r}")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise ValueError(f"{field} contains illegal control characters: {name!r}")
    if "/" in name or "\\" in name or ":" in name:
        raise ValueError(f"{field} must be a single filename without path separators: {name!r}")
    if ".." in name or name.startswith("."):
        raise ValueError(f"{field} contains forbidden dot traversal sequence: {name!r}")
    if not name.lower().endswith(".rvdata2") or len(name) <= len(".rvdata2"):
        raise ValueError(f"{field} must end with '.rvdata2': {name!r}")
    if Path(name).name != name:
        raise ValueError(f"{field} must be a bare filename: {name!r}")
    return name


def _is_int_strict(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _encode_vxace_fixnum(
    value: Any,
    *,
    field: str,
    min_val: int = _RGSS3_FIXNUM_MIN,
    max_val: int = _RGSS3_FIXNUM_MAX,
) -> bytes:
    """校验并编码 32 位 RGSS3 安全 Fixnum（严格限定在 31 位有符号区间及字段业务边界内）。"""
    lo = max(min_val, _RGSS3_FIXNUM_MIN)
    hi = min(max_val, _RGSS3_FIXNUM_MAX)
    if not _is_int_strict(value) or not (lo <= value <= hi):
        raise ValueError(f"{field} must be an int in {lo}..{hi}, got {value!r}")
    return encode_fixnum(value)


def _parse_switch_or_var_id(raw_id: Any, *, kind: str) -> int:
    """解析并校验开关/变量 ID（仅允许正整数或十进制数字串，上限 100_000 防 OOM）。"""
    if isinstance(raw_id, bool):
        raise ValueError(f"Invalid {kind} id: {raw_id!r}")
    if isinstance(raw_id, int):
        idx = raw_id
    elif isinstance(raw_id, str) and raw_id.isascii() and raw_id.isdigit():
        idx = int(raw_id)
    else:
        raise ValueError(f"Invalid {kind} id: {raw_id!r}")
    if not (1 <= idx <= _MAX_SWITCH_VAR_ID):
        raise ValueError(f"{kind} id must be in 1..{_MAX_SWITCH_VAR_ID}, got {raw_id!r}")
    return idx


def _strip_wrappers(node: Any, reader: MarshalReader) -> tuple[Any, str | None]:
    """解开 LINK / USERCLASS / EXTENDED / 非字符串 IVAR，返回 `(inner_node, userclass_name)`。"""
    cur = resolve_link(node, reader)
    user_cls: str | None = None
    while isinstance(cur, tuple) and cur:
        if cur[0] == "USERCLASS":
            if user_cls is None:
                user_cls = cur[1]
            cur = resolve_link(cur[2], reader)
        elif cur[0] == "EXTENDED":
            cur = resolve_link(cur[2], reader)
        elif cur[0] == "IVAR" and isinstance(cur[1], tuple) and cur[1] and cur[1][0] != "STR":
            cur = resolve_link(cur[1], reader)
        else:
            break
    return cur, user_cls


def _count_chunk_link_refs(root: Any, sr: MarshalReader) -> dict[int, int]:
    """统计单 chunk 内全树各对象槽位被 `LINK` 引用的次数（优先复用解析期计数）。"""
    if isinstance(sr, MarshalReader):
        return sr.link_ref_counts
    counts: dict[int, int] = {}
    for node in _walk_nodes(root):
        if node[0] == "LINK":
            counts[node[1]] = counts.get(node[1], 0) + 1
    return counts


def _resolve_object_slot(node: Any, sr: MarshalReader) -> int | None:
    """解析 AST 节点（含 LINK / IVAR / USERCLASS 包装）对应的 Marshal 对象表槽位索引。"""
    slot = sr.find_object_slot(node)
    if slot is not None:
        return slot
    resolved = resolve_link(node, sr)
    slot = sr.find_object_slot(resolved)
    if slot is not None:
        return slot
    if isinstance(resolved, tuple) and resolved and resolved[0] == "IVAR":
        return sr.find_object_slot(resolved[1])
    return None


def _require_exclusive_slot(node: Any, sr: MarshalReader, label: str) -> None:
    slot = _resolve_object_slot(node, sr)
    if slot is None or sr.object_use_count(slot) != 1:
        raise VxAceError(f"Refusing to modify shared or unresolved {label} (LINK slot {slot})")


def _hash_lookup_key(hash_node: Any, key_name: str, reader: MarshalReader) -> Any:
    """按 Symbol 名（兼容字符串键）从 Marshal `HASH` 节点查找对应值节点。"""
    node = resolve_link(hash_node, reader)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return None
    for k, v in node[1]:
        rk = resolve_link(k, reader)
        if isinstance(rk, tuple) and rk:
            if rk[0] == "SYM" and rk[1] == key_name:
                return v
            if rk[0] in ("STR", "IVAR"):
                s = unwrap_str(rk, reader)[0]
                if s == key_name:
                    return v
    return None


def _hash_key_names(hash_node: Any, reader: MarshalReader) -> set[str]:
    node = resolve_link(hash_node, reader)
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


def _walk_nodes(root: Any) -> Iterable[Any]:
    """非递归深度遍历单个 chunk 的 AST 节点（不跟随 LINK，避免重复/环）。"""
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, tuple) or not node:
            continue
        yield node
        tag = node[0]
        if tag == "OBJ":
            for v in reversed(list(node[2].values())):
                stack.append(v)
        elif tag == "ARRAY":
            for item in reversed(node[1]):
                stack.append(item)
        elif tag == "HASH":
            if node[7]:
                stack.append(node[8])
            for k, v in reversed(node[1]):
                stack.append(v)
                stack.append(k)
        elif tag == "IVAR":
            for v in reversed(list(node[2].values())):
                stack.append(v)
            stack.append(node[1])
        elif tag in ("USERCLASS", "EXTENDED", "USERMARSHAL", "DATA"):
            stack.append(node[2])
        elif tag == "STRUCT":
            for v in reversed(list(node[2].values())):
                stack.append(v)


def _create_backup(target_path: Path, versions_root: Path, op_tag: str) -> Path:
    """将目标文件无覆盖备份到 `<versions_root>/<YYYYMMDD_HHMMSS>_<time_ns>_<op_tag>/`。"""
    if versions_root.parent.is_symlink() or versions_root.is_symlink():
        raise ValueError(f"Backup directory must not be a symlink: {versions_root}")
    safe_tag = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in op_tag).strip("_") or "op"
    created_ns = time.time_ns()
    while True:
        ts = datetime.fromtimestamp(created_ns // 10**9).strftime("%Y%m%d_%H%M%S")
        backup_dir = versions_root / f"{ts}_{created_ns:019d}_{safe_tag}"
        try:
            backup_dir.mkdir(parents=True)
            break
        except FileExistsError:
            created_ns += 1
    backup_path = backup_dir / target_path.name
    shutil.copyfile(target_path, backup_path)
    return backup_path


def _atomic_write_bytes(target_path: Path, data: bytes) -> None:
    """同目录临时文件落盘 + `os.replace` 原子替换（按 PID + 线程 ID 隔离临时名）。"""
    tmp_path = target_path.with_name(
        f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _is_real_dir(directory: Path) -> bool:
    """判断路径为非符号链接的真实目录。"""
    return (not directory.is_symlink()) and directory.is_dir()


def _dir_has_rvdata2_file(directory: Path) -> bool:
    """判断目录下是否直接存在任意非软链 `.rvdata2` 常规文件（不递归子目录）。"""
    if not _is_real_dir(directory):
        return False
    try:
        for entry in directory.iterdir():
            if not entry.is_symlink() and entry.is_file() and entry.name.lower().endswith(".rvdata2"):
                return True
    except OSError:
        return False
    return False


class VxAceWorkspace:
    """RPG Maker VX Ace 游戏目录工作区句柄。"""

    def __init__(self, game_dir: str | Path) -> None:
        self.game_dir: Path = Path(game_dir).resolve()
        self._restore_lock = threading.Lock()
        self.data_dir: Path = self.game_dir / "Data"
        default_save_dir = self.game_dir / "Save"
        if _dir_has_rvdata2_file(default_save_dir):
            self.save_dir: Path = default_save_dir
        elif _dir_has_rvdata2_file(self.game_dir):
            self.save_dir = self.game_dir
        elif (
            not _is_real_dir(default_save_dir / "_versions")
            and _is_real_dir(self.game_dir / "_versions")
        ):
            # 根目录存档布局误删全档后，凭根 _versions/ 仍识别为 save_in_root=True 以便回滚恢复
            self.save_dir = self.game_dir
        else:
            self.save_dir = default_save_dir

    # ------------------------------------------------------------------
    # 路径解析与基础读取
    # ------------------------------------------------------------------

    def _resolve_save_path(self, save_name: str, *, must_exist: bool = True) -> Path:
        clean = _validate_single_rvdata2_name(save_name, field="save_name")
        if self.save_dir.is_symlink():
            raise ValueError(f"Save directory must not be a symlink: {self.save_dir}")
        resolved_root = self.save_dir.resolve()
        if not resolved_root.is_relative_to(self.game_dir):
            raise ValueError(f"Save directory escapes game_dir: {self.save_dir}")
        raw_candidate = self.save_dir / clean
        if raw_candidate.is_symlink():
            raise ValueError(f"Save file must not be a symlink: {save_name!r}")
        candidate = raw_candidate.resolve()
        if candidate.parent != resolved_root or not candidate.is_relative_to(self.game_dir):
            raise ValueError(f"save_name escapes Save directory: {save_name!r}")
        if must_exist and not candidate.is_file():
            raise FileNotFoundError(f"Save file not found: {candidate}")
        return candidate

    def _resolve_data_path(self, data_name: str, *, must_exist: bool = True) -> Path:
        clean = _validate_single_rvdata2_name(data_name, field="data_name")
        if self.data_dir.is_symlink():
            raise ValueError(f"Data directory must not be a symlink: {self.data_dir}")
        resolved_root = self.data_dir.resolve()
        if not resolved_root.is_relative_to(self.game_dir):
            raise ValueError(f"Data directory escapes game_dir: {self.data_dir}")
        raw_candidate = self.data_dir / clean
        if raw_candidate.is_symlink():
            raise ValueError(f"Data file must not be a symlink: {data_name!r}")
        candidate = raw_candidate.resolve()
        if candidate.parent != resolved_root or not candidate.is_relative_to(self.game_dir):
            raise ValueError(f"data_name escapes Data directory: {data_name!r}")
        if must_exist and not candidate.is_file():
            raise FileNotFoundError(f"Data file not found: {candidate}")
        return candidate

    def _read_single_data_file(self, data_name: str) -> tuple[Any, MarshalReader] | None:
        path = self._resolve_data_path(data_name, must_exist=False)
        if not path.is_file():
            return None
        raw = path.read_bytes()
        chunks = parse_all_chunks(raw)
        return chunks[0][1], chunks[0][2]

    def _load_save_chunks(self, save_name: str) -> tuple[Path, bytes, list[tuple[int, Any, MarshalReader]]]:
        path = self._resolve_save_path(save_name, must_exist=True)
        raw = path.read_bytes()
        chunks = parse_all_chunks(raw)
        return path, raw, chunks

    def _locate_save_sections(
        self,
        chunks: list[tuple[int, Any, MarshalReader]],
    ) -> tuple[dict[str, Any] | None, tuple[int, Any, MarshalReader]]:
        """从多 chunk 存档中定位 header（可选）与 contents Hash chunk（按 marker 交集数择优）。"""
        header_info: dict[str, Any] | None = None
        contents_chunk: tuple[int, Any, MarshalReader] | None = None
        best_content_score = 0
        content_markers = {"party", "system", "actors", "switches", "variables", "map", "player"}
        header_markers = {"playtime_s", "frame_count", "characters"}

        for base_off, root, sr in chunks:
            keys = _hash_key_names(root, sr)
            content_score = len(keys & content_markers)
            if content_score > 0:
                if content_score > best_content_score:
                    best_content_score = content_score
                    contents_chunk = (base_off, root, sr)
            elif header_info is None and (keys & header_markers):
                playtime = unwrap_str(_hash_lookup_key(root, "playtime_s", sr), sr)[0]
                frame_count = unwrap_int(_hash_lookup_key(root, "frame_count", sr), sr)
                header_info = {
                    "playtime_s": playtime,
                    "frame_count": frame_count,
                }

        if contents_chunk is None:
            raise VxAceError("Could not locate VX Ace save contents hash in .rvdata2 chunks")
        return header_info, contents_chunk

    # ------------------------------------------------------------------
    # 公共只读接口：summary / load_database / inspect_system_sounds
    # ------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        """校验 `Data/` 与存档目录（`Save/` 或游戏根目录），列出可用存档文件与基础元信息。"""
        data_exists = _is_real_dir(self.data_dir)
        save_exists = _is_real_dir(self.save_dir)
        save_in_root = self.save_dir == self.game_dir

        game_title = ""
        system_error: str | None = None
        data_files: list[str] = []
        has_dataex_cache = False
        dataex_size_bytes: int | None = None
        if data_exists:
            data_files = sorted(
                p.name
                for p in self.data_dir.iterdir()
                if not p.is_symlink() and p.is_file() and p.name.lower().endswith(".rvdata2")
            )
            dataex_path = self.data_dir / "DataEx.rvdata2"
            if not dataex_path.is_symlink() and dataex_path.is_file():
                has_dataex_cache = True
                dataex_size_bytes = dataex_path.stat().st_size
            try:
                sys_parsed = self._read_single_data_file("System.rvdata2")
            except (MarshalError, VxAceError, ValueError, OSError) as exc:
                sys_parsed = None
                system_error = str(exc)
            if sys_parsed is not None:
                sroot, sreader = sys_parsed
                sroot = resolve_link(sroot, sreader)
                if isinstance(sroot, tuple) and sroot and sroot[0] == "OBJ":
                    game_title = unwrap_str(sroot[2].get("@game_title"), sreader)[0] or ""

        saves: list[dict[str, Any]] = []
        if save_exists:
            for p in sorted(self.save_dir.iterdir(), key=lambda x: x.name.lower()):
                if p.is_symlink() or not p.is_file() or not p.name.lower().endswith(".rvdata2"):
                    continue
                st = p.stat()
                entry: dict[str, Any] = {
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                    "playtime_s": None,
                    "frame_count": None,
                }
                try:
                    raw = p.read_bytes()
                    chunks = parse_all_chunks(raw)
                    header_info, _ = self._locate_save_sections(chunks)
                    entry["chunks"] = len(chunks)
                    if header_info:
                        entry["playtime_s"] = header_info.get("playtime_s")
                        entry["frame_count"] = header_info.get("frame_count")
                except (MarshalError, VxAceError) as exc:
                    entry["error"] = str(exc)
                saves.append(entry)

        if not data_exists:
            layout_status = "missing_data"
        elif not save_exists:
            layout_status = "data_only_no_saves"
        elif saves:
            layout_status = "ready"
        else:
            layout_status = "ready_no_saves"

        result: dict[str, Any] = {
            "game_dir": str(self.game_dir),
            "data_dir": str(self.data_dir),
            "save_dir": str(self.save_dir),
            "save_in_root": save_in_root,
            "data_exists": data_exists,
            "save_exists": save_exists,
            "data_valid": data_exists and bool(data_files),
            "layout_status": layout_status,
            "valid": data_exists and save_exists,
            "game_title": game_title,
            "data_files": data_files,
            "has_dataex_cache": has_dataex_cache,
            "dataex_size_bytes": dataex_size_bytes,
            "saves": saves,
            "save_count": len(saves),
        }
        if system_error is not None:
            result["system_error"] = system_error
        return result

    def _parse_id_object_array(
        self,
        data_name: str,
        extra_int_fields: tuple[str, ...] = (),
        include_nickname: bool = False,
        include_description: bool = True,
    ) -> dict[int, dict[str, Any]]:
        parsed = self._read_single_data_file(data_name)
        if parsed is None:
            return {}
        root, sr = parsed
        node, _ = _strip_wrappers(root, sr)
        if not (isinstance(node, tuple) and node and node[0] == "ARRAY"):
            raise VxAceError(f"{data_name} root is not an Array")
        result: dict[int, dict[str, Any]] = {}
        for item in node[1]:
            obj = resolve_link(item, sr)
            if is_nil_node(obj) or not (isinstance(obj, tuple) and obj[0] == "OBJ"):
                continue
            ivs = obj[2]
            oid = unwrap_int(ivs.get("@id"), sr)
            if oid is None:
                continue
            rec: dict[str, Any] = {
                "id": oid,
                "name": unwrap_str(ivs.get("@name"), sr)[0] or "",
            }
            if include_nickname:
                rec["nickname"] = unwrap_str(ivs.get("@nickname"), sr)[0] or ""
            if include_description:
                rec["description"] = unwrap_str(ivs.get("@description"), sr)[0] or ""
            for field in extra_int_fields:
                rec[field.lstrip("@")] = unwrap_int(ivs.get(field), sr)
            result[oid] = rec
        return result

    def _parse_map_infos_chunk(
        self,
        root: Any,
        sr: MarshalReader,
        *,
        id_offset: int = 0,
    ) -> dict[int, dict[str, Any]]:
        node, _ = _strip_wrappers(root, sr)
        if not (isinstance(node, tuple) and node and node[0] == "HASH"):
            raise VxAceError("MapInfos.rvdata2 root is not a Hash")
        maps: dict[int, dict[str, Any]] = {}
        for k, v in node[1]:
            mid = unwrap_int(k, sr)
            obj = resolve_link(v, sr)
            if mid is None or not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
                continue
            ivs = obj[2]
            raw_parent = unwrap_int(ivs.get("@parent_id"), sr)
            parent_id = (
                id_offset + raw_parent
                if (id_offset > 0 and raw_parent is not None and raw_parent > 0)
                else raw_parent
            )
            global_id = id_offset + mid
            maps[global_id] = {
                "id": global_id,
                "name": unwrap_str(ivs.get("@name"), sr)[0] or "",
                "parent_id": parent_id,
                "order": unwrap_int(ivs.get("@order"), sr),
            }
        return maps

    def _read_over_map_infos_file(self, div: int) -> tuple[Any, MarshalReader] | None:
        vol_name = "Map" if div == 1 else f"Map{div}"
        if self.data_dir.is_symlink():
            raise ValueError(f"Data directory must not be a symlink: {self.data_dir}")
        resolved_data = self.data_dir.resolve()
        if not resolved_data.is_relative_to(self.game_dir):
            raise ValueError(f"Data directory escapes game_dir: {self.data_dir}")
        raw_vol = resolved_data / vol_name
        if raw_vol.is_symlink():
            raise ValueError(f"Over-map directory must not be a symlink: {vol_name!r}")
        if not raw_vol.exists():
            return None
        resolved_vol = raw_vol.resolve()
        if (
            resolved_vol.parent != resolved_data
            or not resolved_vol.is_relative_to(self.game_dir)
            or not resolved_vol.is_dir()
        ):
            return None
        raw_sub = resolved_vol / "Data"
        if raw_sub.is_symlink():
            raise ValueError(f"Over-map Data directory must not be a symlink: {vol_name}/Data")
        if not raw_sub.exists():
            return None
        resolved_sub = raw_sub.resolve()
        if (
            resolved_sub.parent != resolved_vol
            or not resolved_sub.is_relative_to(self.game_dir)
            or not resolved_sub.is_dir()
        ):
            return None
        raw_info = resolved_sub / "MapInfos.rvdata2"
        if raw_info.is_symlink():
            raise ValueError(f"Over-map MapInfos must not be a symlink: {vol_name}/Data/MapInfos.rvdata2")
        if not raw_info.exists():
            return None
        resolved_info = raw_info.resolve()
        if (
            resolved_info.parent != resolved_sub
            or not resolved_info.is_relative_to(self.game_dir)
            or not resolved_info.is_file()
        ):
            return None
        chunks = parse_all_chunks(resolved_info.read_bytes())
        return chunks[0][1], chunks[0][2]

    def _parse_map_infos(self) -> dict[int, dict[str, Any]]:
        maps: dict[int, dict[str, Any]] = {}
        parsed = self._read_single_data_file("MapInfos.rvdata2")
        if parsed is not None:
            maps.update(self._parse_map_infos_chunk(parsed[0], parsed[1], id_offset=0))
        for div in range(1, 10):
            vol_parsed = self._read_over_map_infos_file(div)
            if vol_parsed is None:
                continue
            for global_id, rec in self._parse_map_infos_chunk(
                vol_parsed[0],
                vol_parsed[1],
                id_offset=div * 1000,
            ).items():
                maps.setdefault(global_id, rec)
        return maps

    def _parse_system_lists(self) -> tuple[dict[int, str], dict[int, str], list[dict[str, Any]]]:
        parsed = self._read_single_data_file("System.rvdata2")
        if parsed is None:
            return {}, {}, []
        root, sr = parsed
        obj = resolve_link(root, sr)
        if not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
            raise VxAceError("System.rvdata2 root is not an RPG::System object")
        ivs = obj[2]

        switches: dict[int, str] = {}
        sw_node, _ = _strip_wrappers(ivs.get("@switches"), sr)
        if isinstance(sw_node, tuple) and sw_node and sw_node[0] == "ARRAY":
            for idx, item in enumerate(sw_node[1]):
                if idx == 0 or is_nil_node(item):
                    continue
                switches[idx] = unwrap_str(item, sr)[0] or ""

        variables: dict[int, str] = {}
        var_node, _ = _strip_wrappers(ivs.get("@variables"), sr)
        if isinstance(var_node, tuple) and var_node and var_node[0] == "ARRAY":
            for idx, item in enumerate(var_node[1]):
                if idx == 0 or is_nil_node(item):
                    continue
                variables[idx] = unwrap_str(item, sr)[0] or ""

        sounds = self._extract_sounds_from_system(obj, sr)
        return switches, variables, sounds

    def _extract_sounds_from_system(self, sys_obj: Any, sr: MarshalReader) -> list[dict[str, Any]]:
        sounds: list[dict[str, Any]] = []
        snd_node, _ = _strip_wrappers(sys_obj[2].get("@sounds"), sr)
        if not (isinstance(snd_node, tuple) and snd_node and snd_node[0] == "ARRAY"):
            return sounds
        for idx, item in enumerate(snd_node[1]):
            se = resolve_link(item, sr)
            if is_nil_node(se) or not (isinstance(se, tuple) and se[0] == "OBJ"):
                sounds.append(
                    {
                        "index": idx,
                        "label": VXACE_SOUND_LABELS.get(idx, f"Sound {idx}"),
                        "name": "",
                        "volume": None,
                        "pitch": None,
                        "muted": True,
                    }
                )
                continue
            se_ivs = se[2]
            name = unwrap_str(se_ivs.get("@name"), sr)[0] or ""
            sounds.append(
                {
                    "index": idx,
                    "label": VXACE_SOUND_LABELS.get(idx, f"Sound {idx}"),
                    "name": name,
                    "volume": unwrap_int(se_ivs.get("@volume"), sr),
                    "pitch": unwrap_int(se_ivs.get("@pitch"), sr),
                    "muted": name == "",
                }
            )
        return sounds

    def load_database(self) -> dict[str, Any]:
        """只读加载 VX Ace 数据库核心表。"""
        if self.data_dir.is_symlink():
            raise ValueError(f"Data directory must not be a symlink: {self.data_dir}")
        if not self.data_dir.is_dir():
            raise FileNotFoundError(f"Data directory not found: {self.data_dir}")
        switches, variables, sounds = self._parse_system_lists()
        return {
            "actors": self._parse_id_object_array(
                "Actors.rvdata2",
                extra_int_fields=("@class_id", "@initial_level", "@max_level"),
                include_nickname=True,
                include_description=True,
            ),
            "classes": self._parse_id_object_array(
                "Classes.rvdata2",
                include_description=False,
            ),
            "items": self._parse_id_object_array(
                "Items.rvdata2",
                extra_int_fields=("@price",),
            ),
            "weapons": self._parse_id_object_array(
                "Weapons.rvdata2",
                extra_int_fields=("@price",),
            ),
            "armors": self._parse_id_object_array(
                "Armors.rvdata2",
                extra_int_fields=("@price",),
            ),
            "skills": self._parse_id_object_array(
                "Skills.rvdata2",
                extra_int_fields=("@mp_cost", "@tp_cost"),
            ),
            "maps": self._parse_map_infos(),
            "switches": switches,
            "variables": variables,
            "sounds": sounds,
        }

    def inspect_system_sounds(self) -> list[dict[str, Any]]:
        """读取 `Data/System.rvdata2` 中的全部系统音效配置。"""
        sys_path = self._resolve_data_path("System.rvdata2", must_exist=True)
        chunks = parse_all_chunks(sys_path.read_bytes())
        root, sr = chunks[0][1], chunks[0][2]
        obj = resolve_link(root, sr)
        if not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
            raise VxAceError("System.rvdata2 root is not an RPG::System object")
        return self._extract_sounds_from_system(obj, sr)

    # ------------------------------------------------------------------
    # 存档内部结构提取器
    # ------------------------------------------------------------------

    def _get_contents_obj(self, contents_hash: Any, key: str, sr: MarshalReader) -> Any:
        raw = _hash_lookup_key(contents_hash, key, sr)
        obj = resolve_link(raw, sr)
        if isinstance(obj, tuple) and obj and obj[0] == "OBJ":
            return obj
        return None

    def _extract_actors_from_contents(
        self, contents_hash: Any, sr: MarshalReader, *, for_write: bool = False
    ) -> list[Any]:
        """提取存档中全部 `Game_Actor` AST 节点（按 `actor_id` 去重排序）。"""
        by_id: dict[int, Any] = {}
        actors_holder = self._get_contents_obj(contents_hash, "actors", sr)
        if actors_holder is not None:
            data_node, _ = _strip_wrappers(actors_holder[2].get("@data"), sr)
            if for_write:
                _require_exclusive_slot(actors_holder, sr, "Game_Actors")
                _require_exclusive_slot(data_node, sr, "Game_Actors.@data")
            if isinstance(data_node, tuple) and data_node:
                candidates: Iterable[Any] = ()
                if data_node[0] == "ARRAY":
                    candidates = data_node[1]
                elif data_node[0] == "HASH":
                    candidates = (v for _, v in data_node[1])
                for elem in candidates:
                    obj = resolve_link(elem, sr)
                    if isinstance(obj, tuple) and obj and obj[0] == "OBJ" and obj[1] == "Game_Actor":
                        aid = unwrap_int(obj[2].get("@actor_id"), sr)
                        if aid is not None and aid not in by_id:
                            by_id[aid] = obj

        # 表外缓存仅供读取，写入必须确认目标来自已校验的 Game_Actors.@data。
        if not by_id and not for_write:
            for obj in sr.objects:
                if isinstance(obj, tuple) and obj and obj[0] == "OBJ" and obj[1] == "Game_Actor":
                    aid = unwrap_int(obj[2].get("@actor_id"), sr)
                    if aid is not None and aid not in by_id:
                        by_id[aid] = obj

        return [by_id[aid] for aid in sorted(by_id)]

    def _extract_inventory_container(
        self,
        container_node: Any,
        sr: MarshalReader,
    ) -> tuple[str, dict[int, int]]:
        """兼容标准 VX Ace `Hash` 与魔改 `USERCLASS Item_List` / `Item_Data{@item_number}`。"""
        inner, user_cls = _strip_wrappers(container_node, sr)
        counts: dict[int, int] = {}
        if not (isinstance(inner, tuple) and inner):
            return "unknown", counts

        if inner[0] == "HASH":
            fmt = "item_list" if user_cls == "Item_List" else (f"userclass:{user_cls}" if user_cls else "hash")
            for k, v in inner[1]:
                iid = unwrap_int(k, sr)
                if iid is None or iid <= 0:
                    continue
                rv = resolve_link(v, sr)
                if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                    cnt = unwrap_int(rv[2].get("@item_number"), sr) or 0
                else:
                    cnt = unwrap_int(rv, sr) or 0
                counts[iid] = cnt
            return fmt, counts

        if inner[0] == "ARRAY":
            fmt = "item_list" if user_cls == "Item_List" else (f"userclass:{user_cls}" if user_cls else "array")
            for idx, elem in enumerate(inner[1]):
                rv = resolve_link(elem, sr)
                if is_nil_node(rv):
                    continue
                if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                    ivs = rv[2]
                    explicit_id = unwrap_int(ivs.get("@item_id"), sr)
                    if explicit_id is None:
                        explicit_id = unwrap_int(ivs.get("@id"), sr)
                    iid = explicit_id if (explicit_id is not None and explicit_id > 0) else idx
                    if iid > 0:
                        counts[iid] = unwrap_int(ivs.get("@item_number"), sr) or 0
                elif idx > 0:
                    val = unwrap_int(rv, sr)
                    if val is not None:
                        counts[idx] = val
            return fmt, counts

        return "unknown", counts

    def _extract_switches_state(
        self,
        contents_hash: Any,
        sr: MarshalReader,
    ) -> tuple[str, dict[int, bool]]:
        holder = self._get_contents_obj(contents_hash, "switches", sr)
        if holder is None:
            return "unknown", {}
        data_node, _ = _strip_wrappers(holder[2].get("@data"), sr)
        values: dict[int, bool] = {}
        if not (isinstance(data_node, tuple) and data_node):
            return "unknown", values
        if data_node[0] == "ARRAY":
            for idx, elem in enumerate(data_node[1]):
                if idx == 0:
                    continue
                b = unwrap_bool(elem, sr)
                values[idx] = bool(b) if b is not None else False
            return "array", values
        if data_node[0] == "HASH":
            for k, v in data_node[1]:
                sid = unwrap_int(k, sr)
                if sid is None or sid <= 0:
                    continue
                b = unwrap_bool(v, sr)
                values[sid] = bool(b) if b is not None else False
            return "hash", values
        return "unknown", values

    def _extract_variables_state(
        self,
        contents_hash: Any,
        sr: MarshalReader,
    ) -> tuple[str, dict[int, Any]]:
        holder = self._get_contents_obj(contents_hash, "variables", sr)
        if holder is None:
            return "unknown", {}
        data_node, _ = _strip_wrappers(holder[2].get("@data"), sr)
        values: dict[int, Any] = {}
        if not (isinstance(data_node, tuple) and data_node):
            return "unknown", values
        if data_node[0] == "ARRAY":
            for idx, elem in enumerate(data_node[1]):
                if idx == 0:
                    continue
                val = unwrap_scalar(elem, sr)
                values[idx] = 0 if val is None else val
            return "array", values
        if data_node[0] == "HASH":
            for k, v in data_node[1]:
                vid = unwrap_int(k, sr)
                if vid is None or vid <= 0:
                    continue
                val = unwrap_scalar(v, sr)
                values[vid] = 0 if val is None else val
            return "hash", values
        return "unknown", values

    def _load_db_name_maps(self) -> dict[str, Any]:
        """尽量加载数据库名称映射（数据库文件缺失时不阻断纯存档读取）。"""
        if not self.data_dir.is_dir():
            return {
                "maps": {},
                "items": {},
                "weapons": {},
                "armors": {},
                "switches": {},
                "variables": {},
            }
        sw_names, var_names, _ = self._parse_system_lists()
        return {
            "maps": self._parse_map_infos(),
            "items": self._parse_id_object_array("Items.rvdata2", include_description=False),
            "weapons": self._parse_id_object_array("Weapons.rvdata2", include_description=False),
            "armors": self._parse_id_object_array("Armors.rvdata2", include_description=False),
            "switches": sw_names,
            "variables": var_names,
        }

    @staticmethod
    def _find_hash_key_node(hash_node: Any, key_name: str, sr: MarshalReader) -> Any | None:
        """在 Marshal HASH 节点中按 Symbol 或字符串键名查找对应值节点。"""
        if not (isinstance(hash_node, tuple) and hash_node and hash_node[0] == "HASH"):
            return None
        for k, v in hash_node[1]:
            rk = resolve_link(k, sr)
            if isinstance(rk, tuple) and rk and rk[0] == "SYM" and rk[1] == key_name:
                return v
            s_key = unwrap_str(k, sr)[0]
            if s_key == key_name:
                return v
        return None

    def _extract_actor_level(
        self,
        raw_level: Any,
        sr: MarshalReader,
    ) -> tuple[int | None, dict[str, int] | None]:
        """提取角色等级，兼容标准 Fixnum `@level` 与魔改多维 Hash（如 `{:base, :class, :tribe}`）。"""
        lvl_node, _ = _strip_wrappers(raw_level, sr)
        if isinstance(lvl_node, tuple) and lvl_node and lvl_node[0] == "HASH":
            detail: dict[str, int] = {}
            for k, v in lvl_node[1]:
                rk = resolve_link(k, sr)
                kname = rk[1] if (isinstance(rk, tuple) and rk and rk[0] == "SYM") else unwrap_str(k, sr)[0]
                ival = unwrap_int(v, sr)
                if isinstance(kname, str) and ival is not None:
                    detail[kname] = ival
            base_val = detail.get("base")
            if base_val is None and detail:
                base_val = next(iter(detail.values()))
            return base_val, (detail or None)
        return unwrap_int(raw_level, sr), None

    # ------------------------------------------------------------------
    # 公共存档只读检查、查询与差异对比接口
    # ------------------------------------------------------------------

    def inspect_save(self, save_name: str) -> dict[str, Any]:
        """解析指定存档的结构化快照（含金币、地图、玩家、系统标志、角色、背包与开关/变量概要）。"""
        _, raw, chunks = self._load_save_chunks(save_name)
        header_info, (_, contents_hash, sr) = self._locate_save_sections(chunks)
        db = self._load_db_name_maps()

        party = self._get_contents_obj(contents_hash, "party", sr)
        player = self._get_contents_obj(contents_hash, "player", sr)
        system = self._get_contents_obj(contents_hash, "system", sr)
        gmap = self._get_contents_obj(contents_hash, "map", sr)

        gold = unwrap_int(party[2].get("@gold"), sr) if party else None
        steps = unwrap_int(party[2].get("@steps"), sr) if party else None

        party_actor_ids: list[int] = []
        if party is not None:
            pa_node, _ = _strip_wrappers(party[2].get("@actors"), sr)
            # 兼容魔改工程（如 Game_Party::BattleMember）将队伍数组包装在 OBJ.@data 中
            if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "OBJ":
                pa_node, _ = _strip_wrappers(pa_node[2].get("@data"), sr)
            if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "ARRAY":
                for elem in pa_node[1]:
                    aid = unwrap_int(elem, sr)
                    if aid is not None:
                        party_actor_ids.append(aid)

        raw_map_id = unwrap_int(gmap[2].get("@map_id"), sr) if gmap else None
        pending_transfer: dict[str, Any] | None = None
        if player is not None and unwrap_bool(player[2].get("@transferring"), sr) is True:
            t_mid = unwrap_int(player[2].get("@new_map_id"), sr)
            t_x = unwrap_int(player[2].get("@new_x"), sr)
            t_y = unwrap_int(player[2].get("@new_y"), sr)
            t_dir = unwrap_int(player[2].get("@new_direction"), sr)
            if t_mid is not None and t_mid > 0:
                pending_transfer = {
                    "map_id": t_mid,
                    "map_name": db["maps"].get(t_mid, {}).get("name", ""),
                    "x": t_x,
                    "y": t_y,
                    "direction": t_dir,
                    "from_map_id": raw_map_id,
                }
        map_id = pending_transfer["map_id"] if pending_transfer is not None else raw_map_id
        map_name = db["maps"].get(map_id, {}).get("name", "") if map_id is not None else ""

        player_info = {
            "x": unwrap_int(player[2].get("@x"), sr) if player else None,
            "y": unwrap_int(player[2].get("@y"), sr) if player else None,
            "move_speed": unwrap_int(player[2].get("@move_speed"), sr) if player else None,
            "through": unwrap_bool(player[2].get("@through"), sr) if player else None,
        }

        system_info = {
            flag: (unwrap_bool(system[2].get(f"@{flag}"), sr) if system else None)
            for flag in _SYSTEM_BOOL_FLAGS
        }

        party_set = set(party_actor_ids)
        actors_list: list[dict[str, Any]] = []
        for actor_obj in self._extract_actors_from_contents(contents_hash, sr):
            ivs = actor_obj[2]
            aid = unwrap_int(ivs.get("@actor_id"), sr)
            lvl_val, lvl_detail = self._extract_actor_level(ivs.get("@level"), sr)
            actor_row: dict[str, Any] = {
                "actor_id": aid,
                "name": unwrap_str(ivs.get("@name"), sr)[0] or "",
                "nickname": unwrap_str(ivs.get("@nickname"), sr)[0] or "",
                "class_id": unwrap_int(ivs.get("@class_id"), sr),
                "level": lvl_val,
                "hp": unwrap_int(ivs.get("@hp"), sr),
                "mp": unwrap_int(ivs.get("@mp"), sr),
                "in_party": aid in party_set,
            }
            if lvl_detail is not None:
                actor_row["level_detail"] = lvl_detail
            actors_list.append(actor_row)

        inv_items: list[dict[str, Any]] = []
        inv_weapons: list[dict[str, Any]] = []
        inv_armors: list[dict[str, Any]] = []
        inv_formats: dict[str, str] = {"items": "unknown", "weapons": "unknown", "armors": "unknown"}

        if party is not None:
            for kind, target_list in (
                ("items", inv_items),
                ("weapons", inv_weapons),
                ("armors", inv_armors),
            ):
                fmt, counts = self._extract_inventory_container(party[2].get(f"@{kind}"), sr)
                inv_formats[kind] = fmt
                name_table = db[kind]
                for iid in sorted(counts):
                    cnt = counts[iid]
                    if cnt > 0:
                        target_list.append(
                            {
                                "id": iid,
                                "name": name_table.get(iid, {}).get("name", ""),
                                "count": cnt,
                            }
                        )

        sw_storage, sw_values = self._extract_switches_state(contents_hash, sr)
        on_ids = sorted(sid for sid, val in sw_values.items() if val is True)
        sw_summary = {
            "storage": sw_storage,
            "total": max(len(sw_values), len(db["switches"])),
            "on_count": len(on_ids),
            "on_ids_preview": on_ids[:20],
        }

        var_storage, var_values = self._extract_variables_state(contents_hash, sr)
        non_zero_vars = [
            {
                "id": vid,
                "name": db["variables"].get(vid, ""),
                "value": val,
            }
            for vid, val in sorted(var_values.items())
            if val not in (0, None, "")
        ]
        var_summary = {
            "storage": var_storage,
            "total": max(len(var_values), len(db["variables"])),
            "non_zero_count": len(non_zero_vars),
            "non_zero_preview": non_zero_vars[:20],
        }

        return {
            "save_name": save_name,
            "file_size": len(raw),
            "chunks": len(chunks),
            "header": header_info,
            "gold": gold,
            "steps": steps,
            "map_id": map_id,
            "map_name": map_name,
            "current_location": {
                "map_id": raw_map_id,
                "map_name": db["maps"].get(raw_map_id, {}).get("name", ""),
                "x": player_info["x"],
                "y": player_info["y"],
            },
            "pending_transfer": pending_transfer,
            "party_actor_ids": party_actor_ids,
            "player": player_info,
            "system": system_info,
            "actors": actors_list,
            "inventory": {
                "items": inv_items,
                "weapons": inv_weapons,
                "armors": inv_armors,
                "formats": inv_formats,
            },
            "switches": sw_summary,
            "variables": var_summary,
        }

    def query_switches(
        self,
        save_name: str,
        *,
        query: str = "",
        only_on: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """分页检索存档开关状态（支持按名称模糊匹配、按 ID 匹配与仅看开启项）。"""
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        _, _, chunks = self._load_save_chunks(save_name)
        _, (_, contents_hash, sr) = self._locate_save_sections(chunks)
        storage, values = self._extract_switches_state(contents_hash, sr)
        sw_names = self._load_db_name_maps()["switches"]

        all_ids = sorted(set(values.keys()) | set(sw_names.keys()))
        q_norm = query.strip().lower()
        q_int = int(q_norm) if q_norm.isdigit() else None

        matched: list[dict[str, Any]] = []
        for sid in all_ids:
            val = values.get(sid, False)
            if only_on and not val:
                continue
            name = sw_names.get(sid, "")
            if q_norm:
                if q_int is not None:
                    if sid != q_int and q_norm not in name.lower():
                        continue
                elif q_norm not in name.lower():
                    continue
            matched.append({"id": sid, "name": name, "value": val})

        return {
            "save_name": save_name,
            "storage": storage,
            "query": query,
            "only_on": only_on,
            "total_matched": len(matched),
            "offset": offset,
            "limit": limit,
            "items": matched[offset : offset + limit],
        }

    def query_variables(
        self,
        save_name: str,
        *,
        query: str = "",
        non_zero: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """分页检索存档变量值（支持按名称模糊匹配、按 ID 匹配与仅看非零项）。"""
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        _, _, chunks = self._load_save_chunks(save_name)
        _, (_, contents_hash, sr) = self._locate_save_sections(chunks)
        storage, values = self._extract_variables_state(contents_hash, sr)
        var_names = self._load_db_name_maps()["variables"]

        all_ids = sorted(set(values.keys()) | set(var_names.keys()))
        q_norm = query.strip().lower()
        q_int = int(q_norm) if q_norm.isdigit() else None

        matched: list[dict[str, Any]] = []
        for vid in all_ids:
            val = values.get(vid, 0)
            if non_zero and val in (0, None, ""):
                continue
            name = var_names.get(vid, "")
            if q_norm:
                if q_int is not None:
                    if vid != q_int and q_norm not in name.lower():
                        continue
                elif q_norm not in name.lower():
                    continue
            matched.append({"id": vid, "name": name, "value": val})

        return {
            "save_name": save_name,
            "storage": storage,
            "query": query,
            "non_zero": non_zero,
            "total_matched": len(matched),
            "offset": offset,
            "limit": limit,
            "items": matched[offset : offset + limit],
        }

    def diff_saves(self, save_a: str, save_b: str) -> dict[str, Any]:
        """对比两个存档的金币、步数、地图、玩家/系统状态、开关、变量与背包物品变化。"""
        _, _, chunks_a = self._load_save_chunks(save_a)
        _, _, chunks_b = self._load_save_chunks(save_b)
        _, (_, hash_a, sr_a) = self._locate_save_sections(chunks_a)
        _, (_, hash_b, sr_b) = self._locate_save_sections(chunks_b)
        db = self._load_db_name_maps()

        snap_a = self.inspect_save(save_a)
        snap_b = self.inspect_save(save_b)

        gold_a, gold_b = snap_a["gold"] or 0, snap_b["gold"] or 0
        steps_a, steps_b = snap_a["steps"] or 0, snap_b["steps"] or 0
        gold_diff = {
            "before": snap_a["gold"],
            "after": snap_b["gold"],
            "delta": gold_b - gold_a,
            "changed": snap_a["gold"] != snap_b["gold"],
        }
        steps_diff = {
            "before": snap_a["steps"],
            "after": snap_b["steps"],
            "delta": steps_b - steps_a,
            "changed": snap_a["steps"] != snap_b["steps"],
        }
        map_diff = {
            "before": {"map_id": snap_a["map_id"], "map_name": snap_a["map_name"]},
            "after": {"map_id": snap_b["map_id"], "map_name": snap_b["map_name"]},
            "changed": snap_a["map_id"] != snap_b["map_id"],
        }

        transfer_diff = {
            "before": snap_a["pending_transfer"],
            "after": snap_b["pending_transfer"],
            "changed": snap_a["pending_transfer"] != snap_b["pending_transfer"],
        }
        player_diff: dict[str, dict[str, Any]] = {}
        for k in ("x", "y", "move_speed", "through"):
            if snap_a["player"].get(k) != snap_b["player"].get(k):
                player_diff[k] = {"before": snap_a["player"].get(k), "after": snap_b["player"].get(k)}

        system_diff: dict[str, dict[str, Any]] = {}
        for k in _SYSTEM_BOOL_FLAGS:
            if snap_a["system"].get(k) != snap_b["system"].get(k):
                system_diff[k] = {"before": snap_a["system"].get(k), "after": snap_b["system"].get(k)}

        _, sw_a = self._extract_switches_state(hash_a, sr_a)
        _, sw_b = self._extract_switches_state(hash_b, sr_b)
        sw_changes: list[dict[str, Any]] = []
        for sid in sorted(set(sw_a.keys()) | set(sw_b.keys())):
            va, vb = sw_a.get(sid, False), sw_b.get(sid, False)
            if va != vb:
                sw_changes.append(
                    {"id": sid, "name": db["switches"].get(sid, ""), "before": va, "after": vb}
                )

        _, var_a = self._extract_variables_state(hash_a, sr_a)
        _, var_b = self._extract_variables_state(hash_b, sr_b)
        var_changes: list[dict[str, Any]] = []
        for vid in sorted(set(var_a.keys()) | set(var_b.keys())):
            va, vb = var_a.get(vid, 0), var_b.get(vid, 0)
            if va != vb:
                rec: dict[str, Any] = {
                    "id": vid,
                    "name": db["variables"].get(vid, ""),
                    "before": va,
                    "after": vb,
                }
                if _is_int_strict(va) and _is_int_strict(vb):
                    rec["delta"] = vb - va
                var_changes.append(rec)

        inv_diff: dict[str, list[dict[str, Any]]] = {"items": [], "weapons": [], "armors": []}
        party_a = self._get_contents_obj(hash_a, "party", sr_a)
        party_b = self._get_contents_obj(hash_b, "party", sr_b)
        for kind in ("items", "weapons", "armors"):
            ca = self._extract_inventory_container(party_a[2].get(f"@{kind}"), sr_a)[1] if party_a else {}
            cb = self._extract_inventory_container(party_b[2].get(f"@{kind}"), sr_b)[1] if party_b else {}
            for iid in sorted(set(ca.keys()) | set(cb.keys())):
                va, vb = ca.get(iid, 0), cb.get(iid, 0)
                if va != vb:
                    inv_diff[kind].append(
                        {
                            "id": iid,
                            "name": db[kind].get(iid, {}).get("name", ""),
                            "before": va,
                            "after": vb,
                            "delta": vb - va,
                        }
                    )

        actors_a = {a["actor_id"]: a for a in snap_a["actors"] if a["actor_id"] is not None}
        actors_b = {a["actor_id"]: a for a in snap_b["actors"] if a["actor_id"] is not None}
        actor_changes: list[dict[str, Any]] = []
        for aid in sorted(set(actors_a.keys()) | set(actors_b.keys())):
            aa, ab = actors_a.get(aid), actors_b.get(aid)
            if aa is None or ab is None:
                actor_changes.append({"actor_id": aid, "before": aa, "after": ab})
                continue
            field_diffs: dict[str, dict[str, Any]] = {}
            for f in ("name", "nickname", "class_id", "level", "hp", "mp", "in_party"):
                if aa.get(f) != ab.get(f):
                    field_diffs[f] = {"before": aa.get(f), "after": ab.get(f)}
            if field_diffs:
                actor_changes.append({"actor_id": aid, "changes": field_diffs})

        has_changes = bool(
            gold_diff["changed"]
            or steps_diff["changed"]
            or map_diff["changed"]
            or transfer_diff["changed"]
            or player_diff
            or system_diff
            or sw_changes
            or var_changes
            or any(inv_diff.values())
            or actor_changes
        )

        return {
            "save_a": save_a,
            "save_b": save_b,
            "gold": gold_diff,
            "steps": steps_diff,
            "map": map_diff,
            "current_location": {"before": snap_a["current_location"], "after": snap_b["current_location"]},
            "pending_transfer": transfer_diff,
            "player": player_diff,
            "system": system_diff,
            "switches": sw_changes,
            "variables": var_changes,
            "inventory": inv_diff,
            "actors": actor_changes,
            "has_changes": has_changes,
        }

    # ------------------------------------------------------------------
    # 无损原位补丁构造辅助函数
    # ------------------------------------------------------------------

    def _patch_scalar_ivar(
        self,
        base_off: int,
        obj_node: Any,
        ivar_name: str,
        new_bytes: bytes,
        desc: str,
    ) -> tuple[int, int, bytes]:
        if obj_node is None or not (isinstance(obj_node, tuple) and obj_node[0] == "OBJ"):
            raise VxAceError(f"Missing target object for {desc}")
        if ivar_name not in obj_node[2]:
            raise VxAceError(f"Missing ivar {ivar_name!r} on {obj_node[1]} for {desc}")
        val_node = obj_node[2][ivar_name]
        if not (isinstance(val_node, tuple) and val_node and val_node[0] in _SCALAR_SAFE_TAGS):
            raise VxAceError(
                f"Cannot safely in-place patch non-scalar node {val_node!r} for {desc}"
            )
        s, e = node_span(val_node)
        return base_off + s, base_off + e, new_bytes

    def _plan_indexed_container_patches(
        self,
        base_off: int,
        container_node: Any,
        sr: MarshalReader,
        updates: dict[int, tuple[Any, bytes]],
        *,
        label: str,
    ) -> tuple[list[tuple[int, int, bytes]], list[dict[str, Any]]]:
        """为 `Game_Switches.@data` / `Game_Variables.@data`（Array 或 Hash）生成零对象漂移补丁。"""
        inner, _ = _strip_wrappers(container_node, sr)
        if not (isinstance(inner, tuple) and inner and inner[0] in ("ARRAY", "HASH")):
            raise VxAceError(f"{label} container is neither Array nor Hash")

        _require_exclusive_slot(inner, sr, label)
        patches: list[tuple[int, int, bytes]] = []
        changes: list[dict[str, Any]] = []

        if inner[0] == "ARRAY":
            arr = inner[1]
            arr_end = inner[3]
            count_start, count_end = inner[4], inner[5]
            orig_len = len(arr)
            extend_map: dict[int, tuple[Any, bytes]] = {}

            for idx in sorted(updates):
                new_val, new_bytes = updates[idx]
                if idx < orig_len:
                    cur_node = arr[idx]
                    if not (isinstance(cur_node, tuple) and cur_node and cur_node[0] in _SCALAR_SAFE_TAGS):
                        raise VxAceError(
                            f"Cannot safely overwrite non-scalar slot {label}[{idx}]: {cur_node!r}"
                        )
                    old_val = unwrap_scalar(cur_node, sr)
                    s, e = node_span(cur_node)
                    if sr.data[s:e] != new_bytes:
                        patches.append((base_off + s, base_off + e, new_bytes))
                        changes.append({"field": f"{label}[{idx}]", "before": old_val, "after": new_val})
                else:
                    extend_map[idx] = (new_val, new_bytes)

            if extend_map:
                new_len = max(extend_map) + 1
                patches.append((base_off + count_start, base_off + count_end, encode_marshal_long(new_len)))
                tail = bytearray()
                for pos_idx in range(orig_len, new_len):
                    if pos_idx in extend_map:
                        new_val, new_bytes = extend_map[pos_idx]
                        tail.extend(new_bytes)
                        changes.append({"field": f"{label}[{pos_idx}]", "before": None, "after": new_val})
                    else:
                        tail.append(ord("0"))
                patches.append((base_off + arr_end, base_off + arr_end, bytes(tail)))

            return patches, changes

        # HASH 存储
        pairs = inner[1]
        count_start, count_end, entries_end = inner[4], inner[5], inner[6]
        existing: dict[int, Any] = {}
        for k, v in pairs:
            kid = unwrap_int(k, sr)
            if kid is not None:
                existing[kid] = v

        added_chunks: list[bytes] = []
        added_count = 0
        for idx in sorted(updates):
            new_val, new_bytes = updates[idx]
            if idx in existing:
                cur_node = existing[idx]
                if not (isinstance(cur_node, tuple) and cur_node and cur_node[0] in _SCALAR_SAFE_TAGS):
                    raise VxAceError(
                        f"Cannot safely overwrite non-scalar hash value {label}[{idx}]: {cur_node!r}"
                    )
                old_val = unwrap_scalar(cur_node, sr)
                s, e = node_span(cur_node)
                if sr.data[s:e] != new_bytes:
                    patches.append((base_off + s, base_off + e, new_bytes))
                    changes.append({"field": f"{label}[{idx}]", "before": old_val, "after": new_val})
            else:
                added_chunks.append(encode_fixnum(idx) + new_bytes)
                added_count += 1
                changes.append({"field": f"{label}[{idx}]", "before": None, "after": new_val})

        if added_count > 0:
            patches.append(
                (base_off + count_start, base_off + count_end, encode_marshal_long(len(pairs) + added_count))
            )
            patches.append((base_off + entries_end, base_off + entries_end, b"".join(added_chunks)))

        return patches, changes

    def _plan_inventory_patches(
        self,
        base_off: int,
        party_obj: Any,
        sr: MarshalReader,
        inv_ops: list[dict[str, Any]],
    ) -> tuple[list[tuple[int, int, bytes]], list[dict[str, Any]]]:
        """同时支持标准 VX Ace `Hash` 背包与魔改 `USERCLASS Item_List`（`Item_Data{@item_number}`）背包。"""
        if party_obj is None:
            raise VxAceError("Missing Game_Party object in save")

        # 按 kind 分组，同 (kind, item_id) 取最后一次赋值防重叠
        grouped: dict[str, dict[int, int]] = {}
        for entry in inv_ops:
            if not isinstance(entry, dict):
                raise ValueError(f"inventory item must be a dict, got {entry!r}")
            kind = entry.get("kind")
            item_id = entry.get("item_id")
            count = entry.get("count")
            if kind not in _INVENTORY_KINDS:
                raise ValueError(f"inventory kind must be one of {sorted(_INVENTORY_KINDS)}, got {kind!r}")
            if not _is_int_strict(item_id) or not (1 <= item_id <= _VXACE_MAX_ITEM_ID):
                raise ValueError(
                    f"inventory item_id must be an int in 1..{_VXACE_MAX_ITEM_ID}, got {item_id!r}"
                )
            if not _is_int_strict(count) or not (0 <= count <= _VXACE_MAX_ITEM_COUNT):
                raise ValueError(
                    f"inventory count must be an int in 0..{_VXACE_MAX_ITEM_COUNT}, got {count!r}"
                )
            grouped.setdefault(kind, {})[item_id] = count

        patches: list[tuple[int, int, bytes]] = []
        changes: list[dict[str, Any]] = []

        for kind, id_counts in grouped.items():
            container = party_obj[2].get(f"@{kind}")
            inner, user_cls = _strip_wrappers(container, sr)
            if not (isinstance(inner, tuple) and inner and inner[0] in ("HASH", "ARRAY")):
                raise VxAceError(f"Unsupported inventory container for @{kind}: {inner!r}")

            _require_exclusive_slot(inner, sr, f"inventory.{kind}")
            if inner[0] == "HASH":
                pairs = inner[1]
                count_start, count_end, entries_end = inner[4], inner[5], inner[6]
                existing_pairs: dict[int, tuple[Any, Any]] = {}
                has_obj_values = False
                for k, v in pairs:
                    kid = unwrap_int(k, sr)
                    rv = resolve_link(v, sr)
                    if isinstance(rv, tuple) and rv and rv[0] == "OBJ":
                        has_obj_values = True
                    if kid is not None:
                        existing_pairs[kid] = (k, v)

                deleted = 0
                added_bytes: list[bytes] = []
                added = 0

                for iid in sorted(id_counts):
                    new_count = id_counts[iid]
                    if iid in existing_pairs:
                        k_node, v_node = existing_pairs[iid]
                        rv = resolve_link(v_node, sr)
                        if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                            old_cnt = unwrap_int(rv[2].get("@item_number"), sr) or 0
                            _require_exclusive_slot(rv, sr, "Item_Data")
                            if old_cnt != new_count:
                                patches.append(
                                    self._patch_scalar_ivar(
                                        base_off,
                                        rv,
                                        "@item_number",
                                        _encode_vxace_fixnum(
                                            new_count,
                                            field=f"inventory.{kind}[{iid}].count",
                                            min_val=0,
                                            max_val=_VXACE_MAX_ITEM_COUNT,
                                        ),
                                        f"inventory.{kind}[{iid}].@item_number",
                                    )
                                )
                                changes.append(
                                    {
                                        "field": f"inventory.{kind}[{iid}]",
                                        "before": old_cnt,
                                        "after": new_count,
                                    }
                                )
                        else:
                            if not (isinstance(v_node, tuple) and v_node and v_node[0] in _SCALAR_SAFE_TAGS):
                                raise VxAceError(
                                    f"Cannot safely patch non-scalar inventory value for {kind}[{iid}]"
                                )
                            old_cnt = unwrap_int(v_node, sr) or 0
                            if new_count == 0 and isinstance(k_node, tuple) and k_node[0] in _SCALAR_SAFE_TAGS:
                                # 标准 VX Ace Hash 归零时移除 (Fixnum, Fixnum) 条目，0 对象表变动
                                ks, _ = node_span(k_node)
                                _, ve = node_span(v_node)
                                patches.append((base_off + ks, base_off + ve, b""))
                                deleted += 1
                                changes.append(
                                    {
                                        "field": f"inventory.{kind}[{iid}]",
                                        "before": old_cnt,
                                        "after": 0,
                                        "action": "removed",
                                    }
                                )
                            elif old_cnt != new_count:
                                vs, ve = node_span(v_node)
                                patches.append(
                                    (
                                        base_off + vs,
                                        base_off + ve,
                                        _encode_vxace_fixnum(
                                            new_count,
                                            field=f"inventory.{kind}[{iid}].count",
                                            min_val=0,
                                            max_val=_VXACE_MAX_ITEM_COUNT,
                                        ),
                                    )
                                )
                                changes.append(
                                    {
                                        "field": f"inventory.{kind}[{iid}]",
                                        "before": old_cnt,
                                        "after": new_count,
                                    }
                                )
                    else:
                        if new_count == 0:
                            continue
                        if has_obj_values:
                            raise VxAceError(
                                f"Cannot insert new Item_Data object into object-backed Hash @{kind} for id={iid}"
                            )
                        added_bytes.append(
                            _encode_vxace_fixnum(
                                iid,
                                field=f"inventory.{kind}.item_id",
                                min_val=1,
                                max_val=_VXACE_MAX_ITEM_ID,
                            )
                            + _encode_vxace_fixnum(
                                new_count,
                                field=f"inventory.{kind}[{iid}].count",
                                min_val=0,
                                max_val=_VXACE_MAX_ITEM_COUNT,
                            )
                        )
                        added += 1
                        changes.append(
                            {
                                "field": f"inventory.{kind}[{iid}]",
                                "before": 0,
                                "after": new_count,
                                "action": "added",
                            }
                        )

                final_len = len(pairs) - deleted + added
                if final_len != len(pairs):
                    patches.append((base_off + count_start, base_off + count_end, encode_marshal_long(final_len)))
                if added > 0:
                    patches.append((base_off + entries_end, base_off + entries_end, b"".join(added_bytes)))
                continue

            # ARRAY（包含魔改 USERCLASS Item_List / Item_Data{@item_number}）
            arr = inner[1]
            obj_by_id: dict[int, Any] = {}
            for idx, elem in enumerate(arr):
                rv = resolve_link(elem, sr)
                if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                    explicit_id = unwrap_int(rv[2].get("@item_id"), sr)
                    if explicit_id is None:
                        explicit_id = unwrap_int(rv[2].get("@id"), sr)
                    iid_key = explicit_id if (explicit_id is not None and explicit_id > 0) else idx
                    if iid_key > 0 and iid_key not in obj_by_id:
                        obj_by_id[iid_key] = rv

            for iid in sorted(id_counts):
                new_count = id_counts[iid]
                target_obj = obj_by_id.get(iid)
                if target_obj is not None:
                    _require_exclusive_slot(target_obj, sr, "Item_Data")
                    old_cnt = unwrap_int(target_obj[2].get("@item_number"), sr) or 0
                    if old_cnt != new_count:
                        patches.append(
                            self._patch_scalar_ivar(
                                base_off,
                                target_obj,
                                "@item_number",
                                _encode_vxace_fixnum(
                                    new_count,
                                    field=f"inventory.{kind}[{iid}].count",
                                    min_val=0,
                                    max_val=_VXACE_MAX_ITEM_COUNT,
                                ),
                                f"inventory.{kind}[{iid}].@item_number",
                            )
                        )
                        changes.append(
                            {
                                "field": f"inventory.{kind}[{iid}]",
                                "before": old_cnt,
                                "after": new_count,
                                "container": user_cls or "Array",
                            }
                        )
                    continue

                if 0 < iid < len(arr) and isinstance(arr[iid], tuple) and arr[iid][0] in _SCALAR_SAFE_TAGS:
                    slot_node = arr[iid]
                    if slot_node[0] == "INT":
                        old_cnt = unwrap_int(slot_node, sr) or 0
                        if old_cnt != new_count:
                            s, e = node_span(slot_node)
                            patches.append(
                                (
                                    base_off + s,
                                    base_off + e,
                                    _encode_vxace_fixnum(
                                        new_count,
                                        field=f"inventory.{kind}[{iid}].count",
                                        min_val=0,
                                        max_val=_VXACE_MAX_ITEM_COUNT,
                                    ),
                                )
                            )
                            changes.append(
                                {
                                    "field": f"inventory.{kind}[{iid}]",
                                    "before": old_cnt,
                                    "after": new_count,
                                    "container": user_cls or "Array",
                                }
                            )
                        continue

                raise VxAceError(
                    f"Item slot {kind}[{iid}] is not initialized in {user_cls or 'Array'} container; "
                    f"cannot create a new Item_Data object without shifting Marshal object table indices"
                )

        return patches, changes

    # ------------------------------------------------------------------
    # 公共写盘接口：mutate_save / wash_actor_names / mutate_system_sounds
    # ------------------------------------------------------------------

    def mutate_save(
        self,
        save_name: str,
        operations: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """无损原位修改 VX Ace 存档，先全量回读校验、再备份 `_versions/` 并原子写回。"""
        if not isinstance(operations, dict):
            raise ValueError("operations must be a dict")
        unknown = set(operations.keys()) - _ALLOWED_MUTATE_KEYS
        if unknown:
            raise ValueError(f"Unsupported mutate_save operation keys: {sorted(unknown)}")

        save_path, orig_data, chunks = self._load_save_chunks(save_name)
        _, (base_off, contents_hash, sr) = self._locate_save_sections(chunks)

        party = self._get_contents_obj(contents_hash, "party", sr)
        player = self._get_contents_obj(contents_hash, "player", sr)
        system = self._get_contents_obj(contents_hash, "system", sr)
        gmap = self._get_contents_obj(contents_hash, "map", sr)
        link_ref_counts = _count_chunk_link_refs(contents_hash, sr)

        patches: list[tuple[int, int, bytes]] = []
        changes: list[dict[str, Any]] = []

        if "gold" in operations or "inventory" in operations:
            _require_exclusive_slot(party, sr, "Game_Party")
        if operations.keys() & {"move_speed", "through", "teleport"}:
            _require_exclusive_slot(player, sr, "Game_Player")
        if operations.keys() & set(_SYSTEM_BOOL_FLAGS):
            _require_exclusive_slot(system, sr, "Game_System")

        # 1. 金币 (0..999_999_999，RGSS3 31-bit Fixnum 安全边界内)
        if "gold" in operations:
            val = operations["gold"]
            gold_bytes = _encode_vxace_fixnum(val, field="gold", min_val=0, max_val=_VXACE_MAX_GOLD)
            old = unwrap_int(party[2].get("@gold"), sr) if party else None
            if old != val:
                patches.append(self._patch_scalar_ivar(base_off, party, "@gold", gold_bytes, "party.@gold"))
                changes.append({"field": "gold", "before": old, "after": val})

        # 2. 移速 (1..6)
        if "move_speed" in operations:
            val = operations["move_speed"]
            speed_bytes = _encode_vxace_fixnum(val, field="move_speed", min_val=1, max_val=6)
            old = unwrap_int(player[2].get("@move_speed"), sr) if player else None
            if old != val:
                patches.append(
                    self._patch_scalar_ivar(base_off, player, "@move_speed", speed_bytes, "player.@move_speed")
                )
                changes.append({"field": "player.move_speed", "before": old, "after": val})

        # 3. 穿墙
        if "through" in operations:
            val = operations["through"]
            if not isinstance(val, bool):
                raise ValueError(f"through must be a bool, got {val!r}")
            old = unwrap_bool(player[2].get("@through"), sr) if player else None
            if old != val:
                patches.append(
                    self._patch_scalar_ivar(base_off, player, "@through", encode_bool(val), "player.@through")
                )
                changes.append({"field": "player.through", "before": old, "after": val})

        # 4. 系统标志（禁遇敌 / 禁存档 / 禁菜单 / 禁编队）
        for flag in _SYSTEM_BOOL_FLAGS:
            if flag in operations:
                val = operations[flag]
                if not isinstance(val, bool):
                    raise ValueError(f"{flag} must be a bool, got {val!r}")
                ivar_name = f"@{flag}"
                old = unwrap_bool(system[2].get(ivar_name), sr) if system else None
                if old != val:
                    patches.append(
                        self._patch_scalar_ivar(base_off, system, ivar_name, encode_bool(val), f"system.{ivar_name}")
                    )
                    changes.append({"field": f"system.{flag}", "before": old, "after": val})

        # 5. 传送 {map_id, x, y}
        if "teleport" in operations:
            tp = operations["teleport"]
            if not isinstance(tp, dict):
                raise ValueError(f"teleport must be a dict, got {tp!r}")
            required_tp = {"map_id", "x", "y"}
            missing_tp = required_tp - set(tp.keys())
            if missing_tp:
                raise ValueError(f"teleport missing required keys: {sorted(missing_tp)}")
            mid, tx, ty = tp["map_id"], tp["x"], tp["y"]
            mid_bytes = _encode_vxace_fixnum(mid, field="teleport.map_id", min_val=1, max_val=_RGSS3_FIXNUM_MAX)
            tx_bytes = _encode_vxace_fixnum(tx, field="teleport.x", min_val=0, max_val=_RGSS3_FIXNUM_MAX)
            ty_bytes = _encode_vxace_fixnum(ty, field="teleport.y", min_val=0, max_val=_RGSS3_FIXNUM_MAX)

            if player is None:
                raise VxAceError("Missing Game_Player object in save")

            old_mid = unwrap_int(gmap[2].get("@map_id"), sr) if gmap else None
            if old_mid != mid:
                # 跨地图传送：严禁原地改写 Game_Map.@map_id，改为修补 Game_Player 原生预约传送标量
                missing_transfer = [k for k in _REQUIRED_TRANSFER_IVARS if k not in player[2]]
                if missing_transfer:
                    raise VxAceError(
                        "Cannot safely perform cross-map teleport: Game_Player missing RGSS3 "
                        f"reserved transfer fields {missing_transfer}"
                    )

                old_transferring = unwrap_bool(player[2].get("@transferring"), sr)
                if old_transferring is not True:
                    patches.append(
                        self._patch_scalar_ivar(
                            base_off, player, "@transferring", encode_bool(True), "player.@transferring"
                        )
                    )
                    changes.append(
                        {"field": "player.transferring", "before": old_transferring, "after": True}
                    )

                for tp_ivar, tp_val, tp_bytes in (
                    ("@new_map_id", mid, mid_bytes),
                    ("@new_x", tx, tx_bytes),
                    ("@new_y", ty, ty_bytes),
                ):
                    old_tp_val = unwrap_int(player[2].get(tp_ivar), sr)
                    if old_tp_val != tp_val:
                        patches.append(
                            self._patch_scalar_ivar(
                                base_off, player, tp_ivar, tp_bytes, f"player.{tp_ivar}"
                            )
                        )
                        changes.append(
                            {"field": f"player.{tp_ivar[1:]}", "before": old_tp_val, "after": tp_val}
                        )

                if "@new_direction" in player[2]:
                    old_dir = unwrap_int(player[2].get("@new_direction"), sr)
                    if old_dir not in _VALID_TRANSFER_DIRECTIONS:
                        patches.append(
                            self._patch_scalar_ivar(
                                base_off,
                                player,
                                "@new_direction",
                                encode_fixnum(2),
                                "player.@new_direction",
                            )
                        )
                        changes.append(
                            {"field": "player.new_direction", "before": old_dir, "after": 2}
                        )
            else:
                # 同地图坐标调整：若存在残留预约传送则复位，随后原位更新坐标及非共享 @real_x/@real_y
                if "@transferring" in player[2] and unwrap_bool(player[2].get("@transferring"), sr) is True:
                    patches.append(
                        self._patch_scalar_ivar(
                            base_off, player, "@transferring", encode_bool(False), "player.@transferring"
                        )
                    )
                    changes.append({"field": "player.transferring", "before": True, "after": False})

                for axis_ivar, axis_val, axis_bytes in (
                    ("@x", tx, tx_bytes),
                    ("@y", ty, ty_bytes),
                ):
                    old_axis = unwrap_int(player[2].get(axis_ivar), sr)
                    if old_axis != axis_val:
                        patches.append(
                            self._patch_scalar_ivar(
                                base_off, player, axis_ivar, axis_bytes, f"player.{axis_ivar}"
                            )
                        )
                        changes.append(
                            {"field": f"player.{axis_ivar[1:]}", "before": old_axis, "after": axis_val}
                        )

                for real_ivar, axis_val, axis_bytes in (
                    ("@real_x", tx, tx_bytes),
                    ("@real_y", ty, ty_bytes),
                ):
                    if real_ivar not in player[2]:
                        continue
                    rnode = player[2][real_ivar]
                    if is_nil_node(rnode):
                        continue
                    if isinstance(rnode, tuple) and rnode and rnode[0] == "INT":
                        if rnode[1] != axis_val:
                            s, e = node_span(rnode)
                            patches.append((base_off + s, base_off + e, axis_bytes))
                        continue
                    resolved_real = resolve_link(rnode, sr)
                    if isinstance(resolved_real, tuple) and resolved_real and resolved_real[0] == "FLOAT":
                        new_payload = encode_float_payload(float(axis_val))
                        if sr.data[resolved_real[2] : resolved_real[3]] != new_payload:
                            is_link = isinstance(rnode, tuple) and bool(rnode) and rnode[0] == "LINK"
                            f_slot = _resolve_object_slot(rnode, sr)
                            total_uses = 1 + link_ref_counts.get(f_slot, 0) if f_slot is not None else 0
                            if is_link or f_slot is None or total_uses > 1:
                                raise VxAceError(
                                    f"Refusing to overwrite shared FLOAT {real_ivar} via LINK "
                                    f"(slot={f_slot}, uses={total_uses})"
                                )
                            patches.append((base_off + resolved_real[2], base_off + resolved_real[3], new_payload))
                        continue
                    raise VxAceError(
                        f"Cannot safely patch unsupported {real_ivar} node: {rnode!r}"
                    )

        # 6. 开关批量改写（单批 <= 500，ID 1..100_000 防 OOM）
        if "switches" in operations:
            sw_ops = operations["switches"]
            if not isinstance(sw_ops, dict):
                raise ValueError("switches must be a dict mapping switch_id -> bool")
            if len(sw_ops) > _MAX_SWITCH_VAR_BATCH:
                raise ValueError(
                    f"switches batch size exceeds limit {_MAX_SWITCH_VAR_BATCH}: {len(sw_ops)}"
                )
            sw_holder = self._get_contents_obj(contents_hash, "switches", sr)
            if sw_holder is None:
                raise VxAceError("Missing Game_Switches object in save")
            parsed_sw: dict[int, tuple[Any, bytes]] = {}
            for raw_id, bval in sw_ops.items():
                sid = _parse_switch_or_var_id(raw_id, kind="switch")
                if not isinstance(bval, bool):
                    raise ValueError(f"switch[{sid}] value must be bool, got {bval!r}")
                parsed_sw[sid] = (bval, encode_bool(bval))
            _require_exclusive_slot(sw_holder, sr, "Game_Switches")
            sw_patches, sw_changes = self._plan_indexed_container_patches(
                base_off, sw_holder[2].get("@data"), sr, parsed_sw, label="switches"
            )
            patches.extend(sw_patches)
            changes.extend(sw_changes)

        # 7. 变量批量改写（单批 <= 500，ID 1..100_000，值受 RGSS3 31-bit Fixnum 约束）
        if "variables" in operations:
            var_ops = operations["variables"]
            if not isinstance(var_ops, dict):
                raise ValueError("variables must be a dict mapping variable_id -> int")
            if len(var_ops) > _MAX_SWITCH_VAR_BATCH:
                raise ValueError(
                    f"variables batch size exceeds limit {_MAX_SWITCH_VAR_BATCH}: {len(var_ops)}"
                )
            var_holder = self._get_contents_obj(contents_hash, "variables", sr)
            if var_holder is None:
                raise VxAceError("Missing Game_Variables object in save")
            parsed_vars: dict[int, tuple[Any, bytes]] = {}
            for raw_id, ival in var_ops.items():
                vid = _parse_switch_or_var_id(raw_id, kind="variable")
                parsed_vars[vid] = (ival, _encode_vxace_fixnum(ival, field=f"variable[{vid}]"))
            _require_exclusive_slot(var_holder, sr, "Game_Variables")
            var_patches, var_changes = self._plan_indexed_container_patches(
                base_off, var_holder[2].get("@data"), sr, parsed_vars, label="variables"
            )
            patches.extend(var_patches)
            changes.extend(var_changes)

        # 8. 角色属性与姓名改写（含 RGSS3 31-bit 边界与全树共享 LINK 校验）
        if "actors" in operations:
            actor_ops = operations["actors"]
            if not isinstance(actor_ops, list):
                raise ValueError("actors must be a list of actor operation dicts")
            actor_map = {
                unwrap_int(a[2].get("@actor_id"), sr): a
                for a in self._extract_actors_from_contents(contents_hash, sr, for_write=True)
            }
            allowed_actor_fields = {"actor_id", "hp", "mp", "level", "name", "nickname"}
            # 按 (aid, text_field) 合并最终值，避免同字段重复条目虚增共享计数
            merged_actor_texts: dict[tuple[int, str], tuple[Any, str]] = {}
            for op in actor_ops:
                if not isinstance(op, dict) or "actor_id" not in op:
                    raise ValueError(f"Each actor op must be a dict with actor_id: {op!r}")
                extra_fields = set(op.keys()) - allowed_actor_fields
                if extra_fields:
                    raise ValueError(f"Unsupported actor op fields: {sorted(extra_fields)}")
                aid = op["actor_id"]
                if not _is_int_strict(aid) or aid not in actor_map:
                    raise VxAceError(f"Game_Actor with actor_id={aid!r} not found in save")
                _require_exclusive_slot(actor_map[aid], sr, f"actor[{aid}]")
                actor_obj = actor_map[aid]
                for stat_name, min_val, max_val in (
                    ("hp", 0, _VXACE_MAX_HP_MP),
                    ("mp", 0, _VXACE_MAX_HP_MP),
                    ("level", 1, _VXACE_MAX_LEVEL),
                ):
                    if stat_name in op:
                        sval = op[stat_name]
                        sval_bytes = _encode_vxace_fixnum(
                            sval,
                            field=f"actor[{aid}].{stat_name}",
                            min_val=min_val,
                            max_val=max_val,
                        )
                        raw_stat = actor_obj[2].get(f"@{stat_name}")
                        if stat_name == "level":
                            lvl_node, _ = _strip_wrappers(raw_stat, sr)
                            if isinstance(lvl_node, tuple) and lvl_node and lvl_node[0] == "HASH":
                                _require_exclusive_slot(lvl_node, sr, f"actor[{aid}].@level")
                                base_val_node = self._find_hash_key_node(lvl_node, "base", sr)
                                if base_val_node is None:
                                    raise VxAceError(f"actor[{aid}].@level hash missing :base entry")
                                old_v = unwrap_int(base_val_node, sr)
                                if old_v != sval:
                                    if not (isinstance(base_val_node, tuple) and base_val_node and base_val_node[0] in _SCALAR_SAFE_TAGS):
                                        raise VxAceError(
                                            f"actor[{aid}].@level[:base] is not a safe inline scalar: {base_val_node!r}"
                                        )
                                    s, e = node_span(base_val_node)
                                    patches.append((base_off + s, base_off + e, sval_bytes))
                                    changes.append(
                                        {"field": f"actor[{aid}].level", "before": old_v, "after": sval}
                                    )
                                continue
                        old_v = unwrap_int(raw_stat, sr)
                        if old_v != sval:
                            patches.append(
                                self._patch_scalar_ivar(
                                    base_off,
                                    actor_obj,
                                    f"@{stat_name}",
                                    sval_bytes,
                                    f"actor[{aid}].@{stat_name}",
                                )
                            )
                            changes.append(
                                {"field": f"actor[{aid}].{stat_name}", "before": old_v, "after": sval}
                            )
                for text_field in ("name", "nickname"):
                    if text_field in op:
                        tval = op[text_field]
                        if not isinstance(tval, str):
                            raise ValueError(f"actor[{aid}].{text_field} must be str, got {tval!r}")
                        ivar_key = f"@{text_field}"
                        if ivar_key not in actor_obj[2]:
                            raise VxAceError(f"actor[{aid}] missing {ivar_key}")
                        merged_actor_texts[(aid, text_field)] = (actor_obj, tval)

            # 全树共享 LINK 校验后再构造字符串补丁，严禁串改跨对象共享文本
            targeted_actor_strs: dict[int, list[dict[str, Any]]] = {}
            for (aid, text_field), (actor_obj, tval) in merged_actor_texts.items():
                ivar_key = f"@{text_field}"
                raw_node = actor_obj[2][ivar_key]
                old_text = unwrap_str(raw_node, sr)[0]
                if old_text is None:
                    raise VxAceError(f"actor[{aid}].{ivar_key} is not a valid string node")
                if old_text == tval:
                    continue
                obj_idx = _resolve_object_slot(raw_node, sr)
                if obj_idx is None:
                    raise VxAceError(f"Unable to locate Marshal object slot for actor[{aid}].{ivar_key}")
                targeted_actor_strs.setdefault(obj_idx, []).append(
                    {
                        "aid": aid,
                        "field": text_field,
                        "desc": f"actor[{aid}].{text_field}",
                        "raw_node": raw_node,
                        "before": old_text,
                        "after": tval,
                    }
                )

            for obj_idx, refs in targeted_actor_strs.items():
                total_uses = 1 + link_ref_counts.get(obj_idx, 0)
                distinct_targets = {item["after"] for item in refs}
                if len(distinct_targets) > 1:
                    raise VxAceError(
                        f"Shared string object #{obj_idx} referenced by multiple actor fields "
                        f"with conflicting target values: {[r['desc'] for r in refs]}"
                    )
                if total_uses > len(refs):
                    raise VxAceError(
                        f"Actor string object #{obj_idx} ({refs[0]['desc']}) is shared via LINK by "
                        f"{total_uses} locations (only {len(refs)} targeted); refusing to mutate shared string"
                    )
                # 优先挑选非 LINK 节点构造补丁（支持裸 STR 合法升级）
                primary = next(
                    (r for r in refs if not (isinstance(r["raw_node"], tuple) and r["raw_node"] and r["raw_node"][0] == "LINK")),
                    refs[0],
                )
                str_patch = build_str_patch(base_off, primary["raw_node"], sr, primary["after"])
                if str_patch is not None:
                    patches.append(str_patch)
                    for item in refs:
                        changes.append(
                            {"field": item["desc"], "before": item["before"], "after": item["after"]}
                        )

        # 9. 背包物品改写
        if "inventory" in operations:
            inv_ops = operations["inventory"]
            if not isinstance(inv_ops, list):
                raise ValueError("inventory must be a list of dicts")
            inv_patches, inv_changes = self._plan_inventory_patches(base_off, party, sr, inv_ops)
            patches.extend(inv_patches)
            changes.extend(inv_changes)

        # 内存全量应用 + Marshal 回读校验（dry_run 下也严格验证！）
        new_data = apply_byte_patches(orig_data, patches, verify=True, orig_chunks=chunks)
        changed = bool(patches) and new_data != orig_data

        backup_path: Path | None = None
        if not dry_run and changed:
            backup_path = _create_backup(save_path, self.save_dir / "_versions", "mutate")
            _atomic_write_bytes(save_path, new_data)

        return {
            "save_name": save_name,
            "dry_run": dry_run,
            "applied": (not dry_run) and changed,
            "changed": changed,
            "patch_count": len(patches),
            "changes": changes,
            "original_size": len(orig_data),
            "new_size": len(new_data),
            "backup_path": str(backup_path) if backup_path else None,
            "verified": True,
        }

    def wash_actor_names(self, save_name: str, *, dry_run: bool = False) -> dict[str, Any]:
        """从 `Data/Actors.rvdata2` 同步所有非空 `@name` / `@nickname`，支持 `LINK` 与防冲突校验。"""
        actors_db = self._parse_id_object_array(
            "Actors.rvdata2",
            include_nickname=True,
            include_description=False,
        )
        if not actors_db:
            raise FileNotFoundError(f"Data/Actors.rvdata2 not found or empty in {self.data_dir}")

        save_path, orig_data, chunks = self._load_save_chunks(save_name)

        def snapshot_actor_stats(chunk_list: list[tuple[int, Any, MarshalReader]]) -> list[tuple[Any, ...]]:
            snap: list[tuple[Any, ...]] = []
            for _, root, reader in chunk_list:
                seen_ids: set[int] = set()
                for node in _walk_nodes(root):
                    if node[0] == "OBJ" and node[1] == "Game_Actor" and id(node) not in seen_ids:
                        seen_ids.add(id(node))
                        ivs = node[2]
                        snap.append(
                            (
                                unwrap_int(ivs.get("@actor_id"), reader),
                                unwrap_int(ivs.get("@level"), reader),
                                unwrap_int(ivs.get("@hp"), reader),
                                unwrap_int(ivs.get("@mp"), reader),
                                unwrap_int(ivs.get("@class_id"), reader),
                            )
                        )
            return snap

        before_stats = snapshot_actor_stats(chunks)

        # (abs_start, abs_end) -> (new_bytes, field_desc, before, after)
        planned: dict[tuple[int, int], tuple[bytes, str, str | None, str]] = {}
        conflicts: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        name_updates = 0
        nickname_updates = 0

        for base_off, root, sr in chunks:
            link_ref_counts = _count_chunk_link_refs(root, sr)
            seen_actors: set[int] = set()
            slot_groups: dict[int, list[dict[str, Any]]] = {}
            for node in _walk_nodes(root):
                if node[0] != "OBJ" or node[1] != "Game_Actor" or id(node) in seen_actors:
                    continue
                seen_actors.add(id(node))
                ivs = node[2]
                aid = unwrap_int(ivs.get("@actor_id"), sr)
                if aid is None or aid not in actors_db:
                    continue
                db_actor = actors_db[aid]
                for field_key, db_key in (("@name", "name"), ("@nickname", "nickname")):
                    target_str = db_actor.get(db_key, "")
                    if not target_str or field_key not in ivs:
                        continue
                    cur_val = ivs[field_key]
                    old_str = unwrap_str(cur_val, sr)[0]
                    if old_str is None or old_str == target_str:
                        continue
                    desc = f"actor[{aid}].{field_key}"
                    obj_idx = _resolve_object_slot(cur_val, sr)
                    if obj_idx is None:
                        conflicts.append(
                            {
                                "field": desc,
                                "reason": "unresolved_object_slot",
                                "wanted": target_str,
                                "kept": old_str,
                            }
                        )
                        continue
                    slot_groups.setdefault(obj_idx, []).append(
                        {
                            "aid": aid,
                            "field_key": field_key,
                            "desc": desc,
                            "cur_val": cur_val,
                            "before": old_str,
                            "after": target_str,
                        }
                    )

            for obj_idx, refs in slot_groups.items():
                total_uses = 1 + link_ref_counts.get(obj_idx, 0)
                distinct_targets = {item["after"] for item in refs}
                if len(distinct_targets) > 1:
                    # 多个角色共享同一字符串但译名冲突：全部跳过不串改，记录冲突明细
                    first = refs[0]
                    for item in refs[1:]:
                        if item["after"] != first["after"]:
                            conflicts.append(
                                {
                                    "field": item["desc"],
                                    "conflicts_with": first["desc"],
                                    "reason": "conflicting_shared_link",
                                    "wanted": item["after"],
                                    "other_wanted": first["after"],
                                    "kept": item["before"],
                                }
                            )
                    continue
                if total_uses > len(refs):
                    # 存在外部共享 LINK（如其他角色未洗字段/资源名/变量引用）：安全跳过防串改
                    for item in refs:
                        conflicts.append(
                            {
                                "field": item["desc"],
                                "reason": "shared_link_external_ref",
                                "total_uses": total_uses,
                                "targeted_uses": len(refs),
                                "wanted": item["after"],
                                "kept": item["before"],
                            }
                        )
                    continue

                primary = next(
                    (
                        r
                        for r in refs
                        if not (isinstance(r["cur_val"], tuple) and r["cur_val"] and r["cur_val"][0] == "LINK")
                    ),
                    refs[0],
                )
                patch = build_str_patch(base_off, primary["cur_val"], sr, primary["after"])
                if patch is None:
                    continue
                span_key = (patch[0], patch[1])
                if span_key in planned:
                    existing_bytes, existing_desc, _, existing_after = planned[span_key]
                    if existing_bytes != patch[2]:
                        conflicts.append(
                            {
                                "field": primary["desc"],
                                "conflicts_with": existing_desc,
                                "wanted": primary["after"],
                                "kept": existing_after,
                            }
                        )
                    continue
                planned[span_key] = (patch[2], primary["desc"], primary["before"], primary["after"])
                for item in refs:
                    if item["field_key"] == "@name":
                        name_updates += 1
                    else:
                        nickname_updates += 1
                    changes.append(
                        {"field": item["desc"], "before": item["before"], "after": item["after"]}
                    )

        patches = [(s, e, nb) for (s, e), (nb, _, _, _) in planned.items()]
        new_data = apply_byte_patches(orig_data, patches, verify=True, orig_chunks=chunks)

        # 额外复核角色数值零意外改动
        new_chunks = parse_all_chunks(new_data)
        after_stats = snapshot_actor_stats(new_chunks)
        if before_stats != after_stats:
            raise VxAceError("Integrity check failed: Game_Actor core stats changed during name wash")

        changed = bool(patches) and new_data != orig_data
        backup_path: Path | None = None
        if not dry_run and changed:
            backup_path = _create_backup(save_path, self.save_dir / "_versions", "wash_names")
            _atomic_write_bytes(save_path, new_data)

        return {
            "save_name": save_name,
            "dry_run": dry_run,
            "applied": (not dry_run) and changed,
            "changed": changed,
            "name_updates": name_updates,
            "nickname_updates": nickname_updates,
            "patch_count": len(patches),
            "changes": changes,
            "conflicts": conflicts,
            "original_size": len(orig_data),
            "new_size": len(new_data),
            "backup_path": str(backup_path) if backup_path else None,
            "verified": True,
        }

    def _plan_system_sounds_patches(
        self,
        base_off: int,
        root: Any,
        sys_obj: Any,
        sr: MarshalReader,
        merged_updates: dict[int, dict[str, Any]],
        *,
        source_label: str = "System.rvdata2",
    ) -> tuple[list[tuple[int, int, bytes]], list[dict[str, Any]]]:
        """为单个 `RPG::System` 对象规划 `@sounds` 原位字节补丁，并执行全树共享 LINK 防护。"""
        if not (isinstance(sys_obj, tuple) and sys_obj and sys_obj[0] == "OBJ"):
            raise VxAceError(f"{source_label} target is not an RPG::System object")

        snd_node, _ = _strip_wrappers(sys_obj[2].get("@sounds"), sr)
        if not (isinstance(snd_node, tuple) and snd_node and snd_node[0] == "ARRAY"):
            raise VxAceError(f"{source_label} missing @sounds array")
        _require_exclusive_slot(sys_obj, sr, source_label)
        _require_exclusive_slot(snd_node, sr, "@sounds")
        sounds_arr = snd_node[1]

        for idx in merged_updates:
            if not (0 <= idx < len(sounds_arr)):
                raise ValueError(
                    f"Sound index out of range 0..{len(sounds_arr) - 1} in {source_label}: {idx!r}"
                )

        # 统计全树每个对象槽位被 LINK 引用的次数，防止误改共享 STR
        link_ref_counts = _count_chunk_link_refs(root, sr)

        # 检查跨槽位共享 STR 对象安全性
        targeted_str_refs: dict[int, list[tuple[int, str]]] = {}
        for idx, spec in merged_updates.items():
            if "name" not in spec:
                continue
            se = resolve_link(sounds_arr[idx], sr)
            if not (isinstance(se, tuple) and se and se[0] == "OBJ"):
                raise VxAceError(f"{source_label} sounds[{idx}] is not a valid RPG::SE object")
            nv = se[2].get("@name")
            obj_idx = _resolve_object_slot(nv, sr)
            if obj_idx is not None:
                targeted_str_refs.setdefault(obj_idx, []).append((idx, spec["name"]))

        for obj_idx, ref_list in targeted_str_refs.items():
            total_uses = 1 + link_ref_counts.get(obj_idx, 0)
            distinct_targets = {tname for _, tname in ref_list}
            if len(distinct_targets) > 1:
                raise VxAceError(
                    f"Shared string object #{obj_idx} in {source_label} referenced by multiple sounds "
                    f"with conflicting target names: {ref_list}"
                )
            if total_uses > len(ref_list):
                raise VxAceError(
                    f"Sound string object #{obj_idx} in {source_label} is shared via LINK by {total_uses} "
                    f"locations (only {len(ref_list)} targeted); refusing to mutate shared string in-place"
                )

        patches: list[tuple[int, int, bytes]] = []
        changes: list[dict[str, Any]] = []

        for idx in sorted(merged_updates):
            spec = merged_updates[idx]
            se = resolve_link(sounds_arr[idx], sr)
            if not (isinstance(se, tuple) and se and se[0] == "OBJ"):
                raise VxAceError(f"{source_label} sounds[{idx}] is not a valid RPG::SE object")
            _require_exclusive_slot(se, sr, "RPG::SE")
            se_ivs = se[2]

            if "name" in spec:
                old_name = unwrap_str(se_ivs.get("@name"), sr)[0] or ""
                str_patch = build_str_patch(base_off, se_ivs.get("@name"), sr, spec["name"])
                if str_patch is not None:
                    patches.append(str_patch)
                    changes.append(
                        {
                            "index": idx,
                            "label": VXACE_SOUND_LABELS.get(idx, f"Sound {idx}"),
                            "field": "name",
                            "before": old_name,
                            "after": spec["name"],
                        }
                    )
            if "volume" in spec:
                old_vol = unwrap_int(se_ivs.get("@volume"), sr)
                if old_vol != spec["volume"]:
                    patches.append(
                        self._patch_scalar_ivar(
                            base_off,
                            se,
                            "@volume",
                            encode_fixnum(spec["volume"]),
                            f"{source_label} sounds[{idx}].@volume",
                        )
                    )
                    changes.append(
                        {
                            "index": idx,
                            "label": VXACE_SOUND_LABELS.get(idx, f"Sound {idx}"),
                            "field": "volume",
                            "before": old_vol,
                            "after": spec["volume"],
                        }
                    )
            if "pitch" in spec:
                old_pitch = unwrap_int(se_ivs.get("@pitch"), sr)
                if old_pitch != spec["pitch"]:
                    patches.append(
                        self._patch_scalar_ivar(
                            base_off,
                            se,
                            "@pitch",
                            encode_fixnum(spec["pitch"]),
                            f"{source_label} sounds[{idx}].@pitch",
                        )
                    )
                    changes.append(
                        {
                            "index": idx,
                            "label": VXACE_SOUND_LABELS.get(idx, f"Sound {idx}"),
                            "field": "pitch",
                            "before": old_pitch,
                            "after": spec["pitch"],
                        }
                    )

        return patches, changes

    def mutate_system_sounds(
        self,
        updates: list[dict[str, Any]],
        *,
        dry_run: bool = False,
        sync_dataex: bool = True,
        sync_dataex_large: bool = False,
    ) -> dict[str, Any]:
        """静音或修改 `Data/System.rvdata2`（并可选同步 `Data/DataEx.rvdata2`）中的系统音效。"""
        if not isinstance(updates, list):
            raise ValueError("updates must be a list of dicts")

        sys_path = self._resolve_data_path("System.rvdata2", must_exist=True)
        orig_data = sys_path.read_bytes()
        chunks = parse_all_chunks(orig_data)
        base_off, root, sr = chunks[0]
        sys_obj = resolve_link(root, sr)
        if not (isinstance(sys_obj, tuple) and sys_obj and sys_obj[0] == "OBJ"):
            raise VxAceError("System.rvdata2 root is not an RPG::System object")

        snd_node, _ = _strip_wrappers(sys_obj[2].get("@sounds"), sr)
        if not (isinstance(snd_node, tuple) and snd_node and snd_node[0] == "ARRAY"):
            raise VxAceError("System.rvdata2 missing @sounds array")
        sounds_arr = snd_node[1]

        # 归并同一 index 的多次更新
        merged_updates: dict[int, dict[str, Any]] = {}
        for item in updates:
            if not isinstance(item, dict) or "index" not in item:
                raise ValueError(f"Each sound update must be a dict with 'index': {item!r}")
            idx = item["index"]
            if not _is_int_strict(idx) or not (0 <= idx < len(sounds_arr)):
                raise ValueError(f"Sound index out of range 0..{len(sounds_arr) - 1}: {idx!r}")
            spec = merged_updates.setdefault(idx, {})
            if item.get("mute") is True:
                spec["name"] = ""
            if "name" in item:
                if not isinstance(item["name"], str):
                    raise ValueError(f"sounds[{idx}].name must be str, got {item['name']!r}")
                spec["name"] = item["name"]
            if "volume" in item:
                vol = item["volume"]
                if not _is_int_strict(vol) or not (0 <= vol <= 100):
                    raise ValueError(f"sounds[{idx}].volume must be int in 0..100, got {vol!r}")
                spec["volume"] = vol
            if "pitch" in item:
                pitch = item["pitch"]
                if not _is_int_strict(pitch) or not (50 <= pitch <= 150):
                    raise ValueError(f"sounds[{idx}].pitch must be int in 50..150, got {pitch!r}")
                spec["pitch"] = pitch

        patches, changes = self._plan_system_sounds_patches(
            base_off,
            root,
            sys_obj,
            sr,
            merged_updates,
            source_label="System.rvdata2",
        )
        new_data = apply_byte_patches(orig_data, patches, verify=True, orig_chunks=chunks)
        changed = bool(patches) and new_data != orig_data

        # 检测并规划 Data/DataEx.rvdata2 同步（在写盘前完成内存 round-trip 校验）
        dataex_path = self._resolve_data_path("DataEx.rvdata2", must_exist=False)
        dataex_sync: dict[str, Any]
        dataex_pending: tuple[Path, bytes] | None = None

        if not dataex_path.is_file():
            dataex_sync = {"detected": False, "action": "not_found"}
        else:
            dataex_size = dataex_path.stat().st_size
            if not sync_dataex:
                dataex_sync = {
                    "detected": True,
                    "action": "disabled",
                    "size_bytes": dataex_size,
                }
            elif dataex_size > _DATAEX_AUTO_SYNC_LIMIT_BYTES and not sync_dataex_large:
                dataex_sync = {
                    "detected": True,
                    "action": "skipped_large_cache",
                    "size_bytes": dataex_size,
                    "hint": "Use CLI --sync-dataex or sync_dataex_large=True for large DataEx.rvdata2 caches",
                }
            else:
                dataex_orig = dataex_path.read_bytes()
                dataex_chunks = parse_all_chunks(dataex_orig)
                target_chunk: tuple[int, Any, Any, MarshalReader] | None = None
                for dbase_off, droot, dsr in dataex_chunks:
                    inner_root, _ = _strip_wrappers(droot, dsr)
                    if isinstance(inner_root, tuple) and inner_root and inner_root[0] == "HASH":
                        sys_val = _hash_lookup_key(inner_root, "system", dsr)
                        resolved_sys = resolve_link(sys_val, dsr)
                        if isinstance(resolved_sys, tuple) and resolved_sys and resolved_sys[0] == "OBJ":
                            target_chunk = (dbase_off, droot, resolved_sys, dsr)
                            break

                if target_chunk is None:
                    dataex_sync = {
                        "detected": True,
                        "action": "skipped_no_system_entry",
                        "applied": False,
                        "changed": False,
                        "size_bytes": dataex_size,
                    }
                else:
                    dbase_off, droot, dataex_sys_obj, dsr = target_chunk
                    dx_patches, dx_changes = self._plan_system_sounds_patches(
                        dbase_off,
                        droot,
                        dataex_sys_obj,
                        dsr,
                        merged_updates,
                        source_label="DataEx.rvdata2",
                    )
                    dataex_new = apply_byte_patches(
                        dataex_orig,
                        dx_patches,
                        verify=True,
                        orig_chunks=dataex_chunks,
                    )
                    dx_changed = bool(dx_patches) and dataex_new != dataex_orig
                    if dx_changed:
                        if not dry_run:
                            dataex_pending = (dataex_path, dataex_new)
                        dataex_sync = {
                            "detected": True,
                            "action": "patched",
                            "applied": False,
                            "changed": True,
                            "changes": dx_changes,
                            "patch_count": len(dx_patches),
                            "size_bytes": len(dataex_new),
                            "original_size": len(dataex_orig),
                            "backup_path": None,
                            "verified": True,
                        }
                    else:
                        dataex_sync = {
                            "detected": True,
                            "action": "unchanged",
                            "applied": False,
                            "changed": False,
                            "patch_count": 0,
                            "size_bytes": len(dataex_orig),
                            "original_size": len(dataex_orig),
                            "backup_path": None,
                            "verified": True,
                        }

        backup_path: Path | None = None
        if not dry_run and changed:
            backup_path = _create_backup(sys_path, self.data_dir / "_versions", "sounds")
            _atomic_write_bytes(sys_path, new_data)

        backups = [str(backup_path)] if backup_path else []
        if dataex_pending is not None:
            dx_path, dx_bytes = dataex_pending
            try:
                dx_backup = _create_backup(dx_path, self.data_dir / "_versions", "sounds_dataex")
                dataex_sync["backup_path"] = str(dx_backup)
                _atomic_write_bytes(dx_path, dx_bytes)
            except (OSError, ValueError) as exc:
                dataex_sync.update(action="failed", changed=False, hint=f"DataEx.rvdata2 写入失败 ({type(exc).__name__})")
            else:
                dataex_sync["applied"] = True
                backups.append(str(dx_backup))

        failed = dataex_sync["action"] == "failed"
        return {
            "dry_run": dry_run,
            "applied": bool(backups),
            "changed": changed or bool(dataex_sync.get("changed")),
            "partial": failed and bool(backups),
            "ok": not failed,
            "patch_count": len(patches) + (0 if failed else dataex_sync.get("patch_count", 0)),
            "changes": changes,
            "original_size": len(orig_data),
            "new_size": len(new_data),
            "backup_paths": backups,
            "backup_path": backups[0] if backups else None,
            "verified": True,
            "dataex_sync": dataex_sync,
        }

    # ------------------------------------------------------------------
    # 备份清单与安全回滚（_versions/）
    # ------------------------------------------------------------------

    def list_backups(self, *, limit: int = 30) -> list[dict[str, Any]]:
        """安全扫描存档与 `Data/_versions/` 两层备份目录，按备份创建时间倒序返回。"""
        if not _is_int_strict(limit) or limit < 0:
            raise ValueError(f"limit must be a non-negative int, got {limit!r}")
        if limit == 0:
            return []

        save_in_root = self.save_dir == self.game_dir
        entries: list[tuple[int, str, dict[str, Any]]] = []
        roots: tuple[tuple[str, str, Path], ...] = (
            ("" if save_in_root else "Save", "save", self.save_dir / "_versions"),
            ("Data", "data", self.data_dir / "_versions"),
        )
        for root_prefix, scope, versions_root in roots:
            parent_dir = versions_root.parent
            if parent_dir.is_symlink() or versions_root.is_symlink() or not versions_root.is_dir():
                continue
            try:
                resolved_root = versions_root.resolve()
            except OSError:
                continue
            if not resolved_root.is_relative_to(self.game_dir):
                continue

            try:
                subdirs = list(versions_root.iterdir())
            except OSError:
                continue

            for subdir in subdirs:
                if subdir.is_symlink() or not subdir.is_dir():
                    continue
                sub_name = subdir.name
                if (
                    not sub_name
                    or sub_name in (".", "..")
                    or sub_name.startswith(".")
                    or "/" in sub_name
                    or "\\" in sub_name
                    or "\x00" in sub_name
                    or any(ord(ch) < 32 for ch in sub_name)
                ):
                    continue
                try:
                    resolved_sub = subdir.resolve()
                except OSError:
                    continue
                if not resolved_sub.is_relative_to(resolved_root) or resolved_sub.parent != resolved_root:
                    continue

                try:
                    # Old backups inherited the source mtime. Use their directory timestamp.
                    parts = sub_name.split("_", 3)
                    stamp = parts[2] if len(parts) == 4 else ""
                    if len(stamp) == 19 and stamp.isascii() and stamp.isdigit():
                        created_ns = int(stamp)
                    else:
                        created_ns = subdir.stat().st_mtime_ns
                    files = list(subdir.iterdir())
                except OSError:
                    continue

                for entry in files:
                    if entry.is_symlink():
                        continue
                    try:
                        clean_name = _validate_single_rvdata2_name(entry.name, field="backup_name")
                    except ValueError:
                        continue
                    try:
                        st = entry.lstat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    try:
                        resolved_entry = entry.resolve()
                    except OSError:
                        continue
                    if not resolved_entry.is_relative_to(resolved_root) or resolved_entry.parent != resolved_sub:
                        continue

                    rel_path = (
                        f"{root_prefix}/_versions/{sub_name}/{clean_name}"
                        if root_prefix
                        else f"_versions/{sub_name}/{clean_name}"
                    )
                    mtime_str = datetime.fromtimestamp(created_ns / 10**9).strftime("%Y-%m-%dT%H:%M:%S")
                    entries.append(
                        (
                            created_ns,
                            rel_path,
                            {
                                "backup_rel_path": rel_path,
                                "scope": scope,
                                "target_name": clean_name,
                                "tag": sub_name,
                                "size": st.st_size,
                                "mtime": mtime_str,
                            },
                        )
                    )

        entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in entries[:limit]]

    def _prepare_restore(self, backup_rel_path: str, dry_run: bool) -> tuple[Path, bytes, dict[str, Any]]:
        """校验备份路径、目标路径与完整 Marshal 数据，此阶段不写盘。"""
        if not isinstance(backup_rel_path, str) or not backup_rel_path:
            raise ValueError("backup_rel_path must be a non-empty string")
        if backup_rel_path.strip() != backup_rel_path:
            raise ValueError(f"backup_rel_path must not have leading/trailing whitespace: {backup_rel_path!r}")
        if "\x00" in backup_rel_path or any(ord(ch) < 32 for ch in backup_rel_path):
            raise ValueError(f"backup_rel_path contains illegal control characters: {backup_rel_path!r}")
        if ":" in backup_rel_path or Path(backup_rel_path).is_absolute() or backup_rel_path.startswith(("/", "\\")):
            raise ValueError(f"backup_rel_path must be a relative path without drive/root prefix: {backup_rel_path!r}")

        norm = backup_rel_path.replace("\\", "/")
        if ".." in norm or "//" in norm:
            raise ValueError(f"backup_rel_path contains forbidden traversal sequence: {backup_rel_path!r}")

        save_in_root = self.save_dir == self.game_dir
        parts = norm.split("/")
        if len(parts) == 3:
            if not save_in_root:
                raise ValueError(
                    f"backup_rel_path must have 4 segments '<Save|Data>/_versions/<subdir>/<file>.rvdata2': {backup_rel_path!r}"
                )
            versions_seg, subdir, filename = parts
            if versions_seg != "_versions":
                raise ValueError(
                    f"backup_rel_path must start with '_versions/' or 'Data/_versions/': {backup_rel_path!r}"
                )
            root_name = ""
            scope = "save"
        elif len(parts) == 4:
            root_name, versions_seg, subdir, filename = parts
            if root_name not in ("Save", "Data") or versions_seg != "_versions":
                raise ValueError(
                    f"backup_rel_path must start with 'Save/_versions/' or 'Data/_versions/': {backup_rel_path!r}"
                )
            if root_name == "Save" and save_in_root:
                raise ValueError(
                    "Save files live in game root; backup_rel_path must start with '_versions/' "
                    f"instead of 'Save/_versions/': {backup_rel_path!r}"
                )
            scope = "save" if root_name == "Save" else "data"
        else:
            expected_fmt = (
                "'_versions/<subdir>/<file>.rvdata2' or 'Data/_versions/<subdir>/<file>.rvdata2'"
                if save_in_root
                else "'<Save|Data>/_versions/<subdir>/<file>.rvdata2'"
            )
            raise ValueError(f"backup_rel_path must match {expected_fmt}: {backup_rel_path!r}")

        if (
            not subdir
            or subdir in (".", "..")
            or "/" in subdir
            or "\\" in subdir
            or ".." in subdir
            or subdir.startswith(".")
            or Path(subdir).name != subdir
        ):
            raise ValueError(f"Invalid backup subdirectory name: {subdir!r}")

        clean_name = _validate_single_rvdata2_name(filename, field="backup_rel_path")
        canonical_rel = (
            f"{root_name}/_versions/{subdir}/{clean_name}"
            if root_name
            else f"_versions/{subdir}/{clean_name}"
        )

        target_root = self.save_dir if scope == "save" else self.data_dir
        versions_root = target_root / "_versions"

        if target_root.is_symlink() or versions_root.is_symlink():
            raise ValueError("Target or _versions directory must not be a symlink")
        subdir_path = versions_root / subdir
        if subdir_path.is_symlink():
            raise ValueError("Backup subdirectory must not be a symlink")
        backup_path = subdir_path / clean_name
        if backup_path.is_symlink():
            raise ValueError("Backup file must not be a symlink")
        if not backup_path.exists() or not backup_path.is_file():
            raise FileNotFoundError(f"Backup file not found: {canonical_rel}")

        resolved_target_root = target_root.resolve()
        resolved_versions = versions_root.resolve()
        resolved_backup = backup_path.resolve()
        if (
            not resolved_target_root.is_relative_to(self.game_dir)
            or not resolved_versions.is_relative_to(resolved_target_root)
            or not resolved_backup.is_relative_to(resolved_versions)
            or resolved_backup.parent.parent != resolved_versions
        ):
            raise ValueError(f"backup_rel_path escapes _versions directory: {backup_rel_path!r}")

        # 读入并验证 Marshal 4.8 完整性（防恢复损坏文件）
        raw = resolved_backup.read_bytes()
        parse_all_chunks(raw)

        target_path = target_root / clean_name
        if target_path.is_symlink():
            raise ValueError(f"Target file must not be a symlink: {target_path}")
        resolved_target = target_path.resolve()
        if resolved_target.parent != resolved_target_root:
            target_label = root_name or "game root"
            raise ValueError(f"Target path escapes {target_label} directory: {clean_name!r}")

        if target_path.exists() and not target_path.is_file():
            raise ValueError("Restore target must be a regular file")
        return target_path, raw, {
            "restored": False,
            "dry_run": dry_run,
            "scope": scope,
            "target_name": clean_name,
            "backup_rel_path": canonical_rel,
            "pre_restore_backup": None,
            "pre_restore_rel_path": None,
            "size": len(raw),
        }

    def restore_backup(self, backup_rel_path: str, *, dry_run: bool = False) -> dict[str, Any]:
        """单文件恢复保留原回执和写入异常契约。"""
        return self.restore_backups([backup_rel_path], dry_run=dry_run)["items"][0]

    def restore_backups(self, backup_rel_paths: list[str], *, dry_run: bool = False) -> dict[str, Any]:
        """先校验全部目标并留底，再逐文件原子替换。失败时按相反顺序补偿。"""
        if type(dry_run) is not bool:
            raise ValueError(f"dry_run must be bool, got {dry_run!r}")
        if not isinstance(backup_rel_paths, list) or not backup_rel_paths:
            raise ValueError("backup_rel_paths must be a non-empty list")
        with self._restore_lock:
            plans = [self._prepare_restore(path, dry_run) for path in backup_rel_paths]
            if len({target for target, _, _ in plans}) != len(plans):
                raise ValueError("Duplicate restore target")
            items = [item for _, _, item in plans]
            result = {
                "ok": True, "dry_run": dry_run, "restored": False, "partial": False,
                "items": items, "backup_rel_paths": [item["backup_rel_path"] for item in items],
                "pre_restore_rel_paths": [], "rolled_back": False, "rollback_failed_paths": [],
            }
            if dry_run:
                return result

            for target, _, item in plans:
                if target.is_file():
                    snapshot = _create_backup(target, target.parent / "_versions", "pre_restore")
                    item["pre_restore_backup"] = str(snapshot)
                    item["pre_restore_rel_path"] = snapshot.relative_to(self.game_dir).as_posix()
                    result["pre_restore_rel_paths"].append(item["pre_restore_rel_path"])

            for index, (target, raw, item) in enumerate(plans):
                try:
                    _atomic_write_bytes(target, raw)
                except OSError as exc:
                    if len(plans) == 1:
                        raise
                    result.update(ok=False, failed_path=item["backup_rel_path"], error=type(exc).__name__)
                    for previous, written, receipt in reversed(plans[:index]):
                        try:
                            snapshot = receipt["pre_restore_backup"]
                            if snapshot is not None:
                                _atomic_write_bytes(previous, Path(snapshot).read_bytes())
                            elif previous.read_bytes() == written:
                                previous.unlink()
                            else:
                                raise OSError("New target changed during rollback")
                        except OSError as rollback_error:
                            receipt["rollback_error"] = type(rollback_error).__name__
                            result["rollback_failed_paths"].append(receipt["backup_rel_path"])
                        else:
                            receipt.update(restored=False, rolled_back=True)
                    result["partial"] = bool(result["rollback_failed_paths"])
                    result["rolled_back"] = index > 0 and not result["partial"]
                    return result
                item["restored"] = True
            result["restored"] = True
            return result


__all__ = [
    "VXACE_SOUND_LABELS",
    "VxAceError",
    "VxAceWorkspace",
]
