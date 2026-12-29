"""RPG Maker VX Ace（RGSS3 / `.rvdata2`）纯标准库离线地图通行度、事件摘要与 BFS 寻路引擎。

严格只读解析 `Data/MapXXX.rvdata2`、`Data/Tilesets.rvdata2` 与 `Data/MapInfos.rvdata2`：
- 忠实实现 RGSS3 `Game_Map#check_passage` 与 `Game_CharacterBase#passable?` 双向通行判定
- 支持瓦片事件（`priority_type == 0 and tile_id > 0 and not through`）、分层地图瓦片（`z=2, 1, 0`）、
  星号瓦片（`flag & 0x10`）、循环卷轴（`scroll_type` 0/1/2/3）与事件阻挡（`priority_type == 1 and not through`）
- 提取传送事件（`code == 201` 固定目标与变量目标）、公共事件（`code == 117`）、开关/变量操作及宝箱/回复/剧情等交互点
- 提供单源 BFS 最短路求解、折线顶点 `vertices` 与中文方向分步段 `segments`
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import struct
from typing import Any

from .marshal48 import (
    MarshalError,
    MarshalReader,
    is_nil_node,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_int,
    unwrap_str,
)
from .vxace import VxAceError


# RGSS3 数字键方向常量（2=下, 4=左, 6=右, 8=上）
DIRECTIONS: tuple[int, ...] = (2, 4, 6, 8)

DIRECTION_DELTAS: dict[int, tuple[int, int]] = {
    2: (0, 1),
    4: (-1, 0),
    6: (1, 0),
    8: (0, -1),
}

DIRECTION_BIT: dict[int, int] = {
    2: 0x01,
    4: 0x02,
    6: 0x04,
    8: 0x08,
}

REVERSE_DIRECTION: dict[int, int] = {
    2: 8,
    4: 6,
    6: 4,
    8: 2,
}

DIRECTION_LABEL_ZH: dict[int, str] = {
    2: "下",
    4: "左",
    6: "右",
    8: "上",
}

SCROLL_TYPE_LABELS: dict[int, str] = {
    0: "无循环",
    1: "竖循环",
    2: "横循环",
    3: "双向循环",
}

EVENT_TRIGGER_LABELS: dict[int, str] = {
    0: "确定键",
    1: "玩家接触",
    2: "事件接触",
    3: "自动执行",
    4: "并行处理",
}

_PASSAGE_STAR_BIT: int = 0x10
_PASSAGE_COUNTER_BIT: int = 0x80
_MIN_MAP_ID: int = 1
_MAX_MAP_ID: int = 9999
_MAX_TABLE_ELEMENTS: int = 16 * 1024 * 1024  # 16M int16 = 32 MiB，防止畸形 Table 触发 OOM
_RELAY_MAX_CMD_GAP: int = 4
_RELAY_BRANCH_BREAK_CODES: frozenset[int] = frozenset(
    {
        101, 102, 103, 104, 105,
        111, 112, 113, 115, 117, 118, 119,
        201, 301, 302, 303, 351, 352, 353, 354,
        401, 402, 403, 404, 411, 412, 413,
    }
)

_CHEST_KEYWORDS: tuple[str, ...] = ("chest", "treasure", "宝箱", "宝物", "箱子")
_RECOVERY_KEYWORDS: tuple[str, ...] = ("recover", "heal", "inn", "spring", "回复", "恢复", "疗伤", "旅馆", "泉")
_FLAME_KEYWORDS: tuple[str, ...] = ("flame", "fire", "torch", "火", "炎", "焰", "篝火")
_CRYSTAL_KEYWORDS: tuple[str, ...] = ("crystal", "水晶", "结晶")

_KEY_EVENT_TAGS: frozenset[str] = frozenset(
    {
        "autorun",
        "parallel",
        "touch",
        "chest",
        "recovery",
        "flame",
        "crystal",
        "shop",
        "save_point",
        "battle",
        "reward",
        "common_event",
        "dialogue",
    }
)


# ---------------------------------------------------------------------------
# 路径安全与基础类型校验
# ---------------------------------------------------------------------------


def _is_int_strict(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_map_id(map_id: Any) -> int:
    """校验地图 ID 为 `1..9999` 正整数，严格拒绝 `bool` 与越界值。"""
    if not _is_int_strict(map_id):
        raise ValueError(f"map_id must be a positive int in {_MIN_MAP_ID}..{_MAX_MAP_ID}, got {map_id!r}")
    if not (_MIN_MAP_ID <= map_id <= _MAX_MAP_ID):
        raise ValueError(f"map_id must be in {_MIN_MAP_ID}..{_MAX_MAP_ID}, got {map_id!r}")
    return map_id


def _validate_coord(coord: Any, *, field: str) -> tuple[int, int]:
    """校验二维整数格子坐标 `(x, y)`，严格拒绝 `bool` 与非二元组。"""
    if not isinstance(coord, (tuple, list)) or len(coord) != 2:
        raise ValueError(f"{field} must be a 2-element (x, y) int coordinate, got {coord!r}")
    x, y = coord[0], coord[1]
    if not _is_int_strict(x) or not _is_int_strict(y):
        raise ValueError(f"{field} coordinates must be ints (not bool), got {coord!r}")
    return (x, y)


def _validate_coord_set(
    coords: Iterable[tuple[int, int]] | None,
    *,
    field: str,
) -> frozenset[tuple[int, int]]:
    if coords is None:
        return frozenset()
    result: set[tuple[int, int]] = set()
    for item in coords:
        result.add(_validate_coord(item, field=field))
    return frozenset(result)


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


def _validate_single_data_filename(name: str) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError(f"data filename must be a non-empty string, got {name!r}")
    if name.strip() != name:
        raise ValueError(f"data filename must not have leading/trailing whitespace: {name!r}")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise ValueError(f"data filename contains illegal control characters: {name!r}")
    if "/" in name or "\\" in name or ":" in name or ".." in name or name.startswith("."):
        raise ValueError(f"data filename must be a safe single segment: {name!r}")
    if not name.lower().endswith(".rvdata2") or len(name) <= len(".rvdata2"):
        raise ValueError(f"data filename must end with '.rvdata2': {name!r}")
    if Path(name).name != name:
        raise ValueError(f"data filename must be a bare filename: {name!r}")
    return name


def _resolve_game_data_dir(game_dir: str | Path) -> tuple[Path, Path]:
    """安全解析 `game_dir` 与其 `Data/` 子目录，拒绝符号链接/目录联接逃逸。"""
    if isinstance(game_dir, str):
        if not game_dir.strip() or "\x00" in game_dir:
            raise ValueError("game_dir must be a valid non-empty path")
        raw_game_dir = Path(game_dir)
    elif isinstance(game_dir, Path):
        if "\x00" in str(game_dir):
            raise ValueError("game_dir must not contain null bytes")
        raw_game_dir = game_dir
    else:
        raise ValueError(f"game_dir must be str or Path, got {type(game_dir).__name__}")

    if _is_link_or_junction(raw_game_dir):
        raise ValueError(f"game_dir must not be a symlink or junction: {raw_game_dir}")

    resolved_game_dir = raw_game_dir.resolve()
    if not resolved_game_dir.is_dir():
        raise FileNotFoundError(f"Game directory not found: {resolved_game_dir}")

    data_dir = resolved_game_dir / "Data"
    if _is_link_or_junction(data_dir):
        raise ValueError(f"Data directory must not be a symlink or junction: {data_dir}")

    resolved_data_dir = data_dir.resolve()
    if not resolved_data_dir.is_relative_to(resolved_game_dir) or resolved_data_dir.parent != resolved_game_dir:
        raise ValueError(f"Data directory escapes game_dir: {data_dir}")
    if not resolved_data_dir.is_dir():
        raise FileNotFoundError(f"Data directory not found: {data_dir}")
    return resolved_game_dir, resolved_data_dir


def _resolve_safe_data_file(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
    filename: str,
    *,
    must_exist: bool,
) -> Path | None:
    """安全解析 `Data/<filename>`，严格拒绝符号链接与目录逃逸。"""
    clean = _validate_single_data_filename(filename)
    raw_candidate = resolved_data_dir / clean
    if _is_link_or_junction(raw_candidate):
        raise ValueError(f"Data file must not be a symlink or junction: {clean!r}")
    candidate = raw_candidate.resolve()
    if candidate.parent != resolved_data_dir or not candidate.is_relative_to(resolved_game_dir):
        raise ValueError(f"Data file escapes game_dir/Data: {clean!r}")
    if not candidate.exists():
        if must_exist:
            raise FileNotFoundError(f"Data file not found: {candidate}")
        return None
    if not candidate.is_file():
        raise ValueError(f"Data path is not a regular file: {candidate}")
    return candidate


def _over_map_dir_name(div: int) -> str:
    """RGSS3 超 999 地图分卷目录名：`div=1 -> 'Map'`，`div>=2 -> f'Map{div}'`。"""
    if div == 1:
        return "Map"
    return f"Map{div}"


def _resolve_safe_over_map_file(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
    div: int,
    filename: str,
    *,
    must_exist: bool,
) -> Path | None:
    """安全解析多卷扩展地图目录 `Data/Map{''|div}/Data/<filename>`，逐级拒绝对符号链接与逃逸。"""
    clean = _validate_single_data_filename(filename)
    vol_name = _over_map_dir_name(div)
    raw_vol = resolved_data_dir / vol_name
    if _is_link_or_junction(raw_vol):
        raise ValueError(f"Over-map directory must not be a symlink or junction: {vol_name!r}")
    if not raw_vol.exists():
        if must_exist:
            raise FileNotFoundError(f"Data file not found: {raw_vol / 'Data' / clean}")
        return None
    resolved_vol = raw_vol.resolve()
    if (
        resolved_vol.parent != resolved_data_dir
        or not resolved_vol.is_relative_to(resolved_game_dir)
        or not resolved_vol.is_dir()
    ):
        if must_exist:
            raise ValueError(f"Invalid over-map directory: {vol_name!r}")
        return None

    raw_sub = resolved_vol / "Data"
    if _is_link_or_junction(raw_sub):
        raise ValueError(f"Over-map Data directory must not be a symlink or junction: {vol_name}/Data")
    if not raw_sub.exists():
        if must_exist:
            raise FileNotFoundError(f"Data file not found: {raw_sub / clean}")
        return None
    resolved_sub = raw_sub.resolve()
    if (
        resolved_sub.parent != resolved_vol
        or not resolved_sub.is_relative_to(resolved_game_dir)
        or not resolved_sub.is_dir()
    ):
        if must_exist:
            raise ValueError(f"Invalid over-map Data directory: {vol_name}/Data")
        return None

    raw_file = resolved_sub / clean
    if _is_link_or_junction(raw_file):
        raise ValueError(f"Over-map file must not be a symlink or junction: {vol_name}/Data/{clean}")
    candidate = raw_file.resolve()
    if candidate.parent != resolved_sub or not candidate.is_relative_to(resolved_game_dir):
        raise ValueError(f"Over-map file escapes game_dir/Data: {vol_name}/Data/{clean}")
    if not candidate.exists():
        if must_exist:
            raise FileNotFoundError(f"Data file not found: {candidate}")
        return None
    if not candidate.is_file():
        raise ValueError(f"Over-map path is not a regular file: {candidate}")
    return candidate


def _resolve_safe_map_file(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
    map_id: int,
) -> tuple[Path, str, int]:
    """解析地图文件：优先 `Data/Map{map_id:03d}.rvdata2`，超 999 时自动回退多卷 `Data/Map{''|div}/Data/Map{mod:03d}.rvdata2`。

    返回 `(path, display_label, transfer_volume_offset)`：来自多卷目录时 `transfer_volume_offset = div * 1000`。
    """
    direct_name = f"Map{map_id:03d}.rvdata2"
    direct_path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        direct_name,
        must_exist=(map_id < 1000),
    )
    if direct_path is not None:
        return direct_path, direct_name, 0

    div, mod = divmod(map_id, 1000)
    mod_name = f"Map{mod:03d}.rvdata2"
    over_path = _resolve_safe_over_map_file(
        resolved_game_dir,
        resolved_data_dir,
        div,
        mod_name,
        must_exist=False,
    )
    if over_path is not None:
        label = f"{_over_map_dir_name(div)}/Data/{mod_name}"
        return over_path, label, div * 1000

    expected_over = resolved_data_dir / _over_map_dir_name(div) / "Data" / mod_name
    raise FileNotFoundError(
        f"Data file not found: {resolved_data_dir / direct_name} (also checked {expected_over})"
    )


def _read_marshal_root(path: Path) -> tuple[Any, MarshalReader]:
    """读取单个 `.rvdata2` 文件并返回首 chunk 根节点与解析器。"""
    try:
        raw = path.read_bytes()
        chunks = parse_all_chunks(raw)
    except MarshalError as exc:
        raise VxAceError(f"Failed to parse Marshal 4.8 file {path.name!r}: {exc}") from exc
    return chunks[0][1], chunks[0][2]


# ---------------------------------------------------------------------------
# Marshal 4.8 AST 与 RGSS3 Table 辅助解析
# ---------------------------------------------------------------------------


def _strip_wrappers(node: Any, reader: MarshalReader) -> Any:
    """解开 LINK / USERCLASS / EXTENDED / 非字符串 IVAR 包装层。"""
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


def _parse_rgss_table(
    node: Any,
    reader: MarshalReader,
    *,
    signed: bool,
    label: str,
) -> tuple[int, int, int, tuple[int, ...]]:
    """解析 RGSS3 `Table`（`USERDEF` 小端 `<5I` 头 + 16-bit 数据体）。

    返回 `(xsize, ysize, zsize, values)`。
    """
    resolved = _strip_wrappers(node, reader)
    if not (isinstance(resolved, tuple) and len(resolved) >= 3 and resolved[0] == "USERDEF"):
        raise VxAceError(f"{label} is not a RGSS3 Table USERDEF node")
    cls_name, raw = resolved[1], resolved[2]
    if cls_name != "Table" or not isinstance(raw, (bytes, bytearray)):
        raise VxAceError(f"{label} expected USERDEF 'Table', got {cls_name!r}")
    if len(raw) < 20:
        raise VxAceError(f"{label} Table binary too short: {len(raw)} bytes")

    dims, xsize, ysize, zsize, total = struct.unpack_from("<5I", raw, 0)
    if dims not in (1, 2, 3):
        raise VxAceError(f"{label} Table has invalid dimensions: {dims}")
    expected_total = xsize * ysize * zsize
    if total != expected_total:
        raise VxAceError(
            f"{label} Table element count mismatch: header={total}, x*y*z={expected_total}"
        )
    if total > _MAX_TABLE_ELEMENTS:
        raise VxAceError(f"{label} Table exceeds element safety cap: {total}")
    expected_bytes = 20 + total * 2
    if len(raw) != expected_bytes:
        raise VxAceError(
            f"{label} Table byte length mismatch: got {len(raw)}, expected {expected_bytes}"
        )
    if total == 0:
        return xsize, ysize, zsize, ()
    fmt = f"<{total}{'h' if signed else 'H'}"
    values = struct.unpack_from(fmt, raw, 20)
    return xsize, ysize, zsize, values


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VxAceTransfer:
    """单个事件指令中的场所移动（`code == 201`）目标描述。"""

    page: int
    variable_based: bool
    target_map_id: int | None
    target_map_name: str
    target_x: int | None
    target_y: int | None
    direction: int = 0
    target_map_id_var: int | None = None
    target_x_var: int | None = None
    target_y_var: int | None = None
    relay_var_id: int | None = None
    relay_target_map_id: int | None = None
    relay_target_map_name: str = ""

    @property
    def effective_target_map_id(self) -> int | None:
        """若为跨卷中继变量传送则返回真实中继目标地图 ID，否则返回直接目标地图 ID。"""
        if self.relay_target_map_id is not None:
            return self.relay_target_map_id
        return self.target_map_id

    @property
    def effective_target_map_name(self) -> str:
        """返回真实连通目标地图名称（优先跨卷中继目标）。"""
        if self.relay_target_map_id is not None:
            return self.relay_target_map_name
        return self.target_map_name

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "variable_based": self.variable_based,
            "target_map_id": self.target_map_id,
            "target_map_name": self.target_map_name,
            "target_x": self.target_x,
            "target_y": self.target_y,
            "direction": self.direction,
            "target_map_id_var": self.target_map_id_var,
            "target_x_var": self.target_x_var,
            "target_y_var": self.target_y_var,
            "relay_var_id": self.relay_var_id,
            "relay_target_map_id": self.relay_target_map_id,
            "relay_target_map_name": self.relay_target_map_name,
        }


@dataclass(frozen=True, slots=True)
class VxAceMapEvent:
    """解析后的单个地图事件元数据与语义摘要。"""

    id: int
    name: str
    x: int
    y: int
    pages_count: int
    trigger: int | None
    priority_type: int | None
    through: bool
    tile_id: int
    character_name: str
    transfers: tuple[VxAceTransfer, ...] = ()
    common_events: tuple[int, ...] = ()
    sets_switches: tuple[dict[str, Any], ...] = ()
    sets_variables: tuple[dict[str, Any], ...] = ()
    sets_self_switches: tuple[dict[str, Any], ...] = ()
    tags: tuple[str, ...] = ()
    has_adjacent_interact_page: bool = False
    has_counter_interact_page: bool = False

    @property
    def is_tile_event(self) -> bool:
        """是否为参与 RGSS3 `check_passage` 的下方事件瓦片。"""
        return self.priority_type == 0 and self.tile_id > 0 and not self.through

    @property
    def is_blocking(self) -> bool:
        """是否为与玩家同层且未穿透的阻挡事件。"""
        return self.priority_type == 1 and not self.through

    @property
    def is_adjacent_interactable(self) -> bool:
        """是否可由玩家在相邻格面向触发（RGSS3 同层 priority_type==1 且 trigger in 0..2）。"""
        return self.has_adjacent_interact_page or (
            self.priority_type == 1 and self.trigger in (0, 1, 2)
        )

    @property
    def is_counter_interactable(self) -> bool:
        """是否可由玩家隔着柜台瓦片按确定键触发（RGSS3 priority_type==1 且 trigger==0）。"""
        return self.has_counter_interact_page or (
            self.priority_type == 1 and self.trigger == 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "pages_count": self.pages_count,
            "trigger": self.trigger,
            "trigger_label": EVENT_TRIGGER_LABELS.get(self.trigger, "") if self.trigger is not None else "",
            "priority_type": self.priority_type,
            "through": self.through,
            "tile_id": self.tile_id,
            "character_name": self.character_name,
            "transfers": [tr.to_dict() for tr in self.transfers],
            "common_events": list(self.common_events),
            "sets_switches": [dict(item) for item in self.sets_switches],
            "sets_variables": [dict(item) for item in self.sets_variables],
            "sets_self_switches": [dict(item) for item in self.sets_self_switches],
            "tags": list(self.tags),
        }


@dataclass(frozen=True, slots=True)
class VxAceMapData:
    """离线加载完成的 VX Ace 地图与图块通行度模型。"""

    map_id: int
    map_name: str
    display_name: str
    width: int
    height: int
    zsize: int
    tileset_id: int
    tileset_name: str
    scroll_type: int
    data: tuple[int, ...]
    tileset_flags: tuple[int, ...]
    events: tuple[VxAceMapEvent, ...]
    blocked_coords: frozenset[tuple[int, int]]
    tile_events_by_coord: dict[tuple[int, int], tuple[int, ...]]

    def is_valid(self, x: int, y: int) -> bool:
        """判断坐标 `(x, y)` 是否在地图边界内。"""
        return 0 <= x < self.width and 0 <= y < self.height

    def round_x(self, x: int) -> int:
        """按横向循环卷轴（`scroll_type in (2, 3)`）规整 X 坐标。"""
        if self.scroll_type in (2, 3) and self.width > 0:
            return x % self.width
        return x

    def round_y(self, y: int) -> int:
        """按竖向循环卷轴（`scroll_type in (1, 3)`）规整 Y 坐标。"""
        if self.scroll_type in (1, 3) and self.height > 0:
            return y % self.height
        return y

    def step_coord(self, x: int, y: int, direction: int) -> tuple[int, int]:
        """计算从 `(x, y)` 沿方向 `direction`（2/4/6/8）迈出一步后的规整坐标。"""
        delta = DIRECTION_DELTAS.get(direction)
        if delta is None:
            raise ValueError(f"Invalid RGSS3 direction: {direction!r} (expected 2, 4, 6, or 8)")
        return self.round_x(x + delta[0]), self.round_y(y + delta[1])

    def tile_id_at(self, x: int, y: int, z: int) -> int:
        """读取指定 `(x, y, z)` 层的瓦片 ID；越界返回 `0`。"""
        if not self.is_valid(x, y) or not (0 <= z < self.zsize):
            return 0
        idx = x + y * self.width + z * self.width * self.height
        if 0 <= idx < len(self.data):
            return self.data[idx]
        return 0

    def check_passage(self, x: int, y: int, bit: int) -> bool:
        """精确执行 RGSS3 `Game_Map#check_passage(x, y, bit)`。

        判定顺序：
        1. 该格所有 `priority_type == 0 and tile_id > 0 and not through` 的事件瓦片；
        2. 地图分层瓦片，严格按 `z = 2, 1, 0` 顺序（跳过 `z = 3` 阴影层）。
        规则：
        - `tid <= 0` 或越出 `tileset_flags` 范围跳过；
        - `flag = tileset_flags[tid] & 0xFFFF`；
        - 若 `(flag & 0x10) != 0`（星号瓦片）跳过；
        - 若 `(flag & bit) == 0` 返回 `True`；
        - 若 `(flag & bit) == bit` 返回 `False`；
        - 若全部层均跳过返回 `False`。
        """
        if not _is_int_strict(bit) or bit <= 0 or bit > 0xFFFF:
            raise ValueError(f"passage bit must be an int in 1..0xFFFF, got {bit!r}")
        if not self.is_valid(x, y):
            return False

        flags = self.tileset_flags
        flags_len = len(flags)

        # 1. 事件瓦片优先于地图瓦片
        tile_events = self.tile_events_by_coord.get((x, y))
        if tile_events:
            for tid in tile_events:
                if tid <= 0 or tid >= flags_len:
                    continue
                flag = flags[tid] & 0xFFFF
                if (flag & _PASSAGE_STAR_BIT) != 0:
                    continue
                if (flag & bit) == 0:
                    return True
                if (flag & bit) == bit:
                    return False

        # 2. 按 z = 2, 1, 0 顺序检查地图瓦片
        layer_stride = self.width * self.height
        base_xy = x + y * self.width
        max_z = min(2, self.zsize - 1)
        for z in range(max_z, -1, -1):
            tid = self.data[base_xy + z * layer_stride]
            if tid <= 0 or tid >= flags_len:
                continue
            flag = flags[tid] & 0xFFFF
            if (flag & _PASSAGE_STAR_BIT) != 0:
                continue
            if (flag & bit) == 0:
                return True
            if (flag & bit) == bit:
                return False

        return False

    def is_counter(self, x: int, y: int) -> bool:
        """精确执行 RGSS3 `Game_Map#counter?(x, y)`（任一层瓦片带 `0x80` 柜台标志）。"""
        if not self.is_valid(x, y):
            return False
        flags = self.tileset_flags
        flags_len = len(flags)

        tile_events = self.tile_events_by_coord.get((x, y))
        if tile_events:
            for tid in tile_events:
                if 0 < tid < flags_len and (flags[tid] & _PASSAGE_COUNTER_BIT) != 0:
                    return True

        layer_stride = self.width * self.height
        base_xy = x + y * self.width
        max_z = min(2, self.zsize - 1)
        for z in range(max_z, -1, -1):
            tid = self.data[base_xy + z * layer_stride]
            if 0 < tid < flags_len and (flags[tid] & _PASSAGE_COUNTER_BIT) != 0:
                return True
        return False

    def can_step(
        self,
        x: int,
        y: int,
        direction: int,
        *,
        ignore_event_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
        avoid_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    ) -> bool:
        """精确判断能否从 `(x, y)` 沿 `direction`（2/4/6/8）迈出一步。

        校验内容：
        1. 起点与规整后的目标格均在地图有效范围内（支持 `scroll_type` 循环卷轴）；
        2. 目标格不在 `avoid_coords` 避让集合中；
        3. 离开 `(x, y)` 方向 `bit(d)` 与进入 `(nx, ny)` 反方向 `bit(reverse(d))` 双向均通过 `check_passage`；
        4. 目标格不在 `blocked_coords` 阻挡事件格中（若在 `ignore_event_coords` 豁免集合中则放行）。
        """
        if direction not in DIRECTION_BIT:
            raise ValueError(f"Invalid RGSS3 direction: {direction!r} (expected 2, 4, 6, or 8)")
        if not self.is_valid(x, y):
            return False

        nx, ny = self.step_coord(x, y, direction)
        if not self.is_valid(nx, ny):
            return False

        target = (nx, ny)
        if avoid_coords and target in avoid_coords:
            return False

        if not self.check_passage(x, y, DIRECTION_BIT[direction]):
            return False
        if not self.check_passage(nx, ny, DIRECTION_BIT[REVERSE_DIRECTION[direction]]):
            return False

        if target in self.blocked_coords:
            if not (ignore_event_coords and target in ignore_event_coords):
                return False

        return True

    def passable_neighbors(
        self,
        x: int,
        y: int,
        *,
        ignore_event_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
        avoid_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    ) -> list[tuple[int, tuple[int, int]]]:
        """返回从 `(x, y)` 一步可达的全部 `(direction, (nx, ny))` 邻居列表。"""
        neighbors: list[tuple[int, tuple[int, int]]] = []
        for d in DIRECTIONS:
            if self.can_step(
                x,
                y,
                d,
                ignore_event_coords=ignore_event_coords,
                avoid_coords=avoid_coords,
            ):
                neighbors.append((d, self.step_coord(x, y, d)))
        return neighbors


# ---------------------------------------------------------------------------
# MapInfos / Tilesets / MapXXX 加载器
# ---------------------------------------------------------------------------


def _parse_map_names_file(path: Path, *, id_offset: int = 0) -> dict[int, str]:
    root, sr = _read_marshal_root(path)
    node = _strip_wrappers(root, sr)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        raise VxAceError(f"{path.name} root is not a Hash")
    names: dict[int, str] = {}
    for k, v in node[1]:
        mid = unwrap_int(k, sr)
        obj = resolve_link(v, sr)
        if mid is None or not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
            continue
        names[id_offset + mid] = unwrap_str(obj[2].get("@name"), sr)[0] or ""
    return names


def _load_map_names(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
) -> dict[int, str]:
    """只读解析主卷 `Data/MapInfos.rvdata2` 及多卷 `Data/Map{''|div}/Data/MapInfos.rvdata2` 获取 `{map_id: name}` 映射。"""
    names: dict[int, str] = {}
    base_path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        "MapInfos.rvdata2",
        must_exist=False,
    )
    if base_path is not None:
        names.update(_parse_map_names_file(base_path, id_offset=0))

    max_div = _MAX_MAP_ID // 1000
    for div in range(1, max_div + 1):
        vol_path = _resolve_safe_over_map_file(
            resolved_game_dir,
            resolved_data_dir,
            div,
            "MapInfos.rvdata2",
            must_exist=False,
        )
        if vol_path is None:
            continue
        for global_id, map_name in _parse_map_names_file(vol_path, id_offset=div * 1000).items():
            names.setdefault(global_id, map_name)
    return names


def _load_tileset_flags(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
    tileset_id: int,
) -> tuple[str, tuple[int, ...]]:
    """读取 `Data/Tilesets.rvdata2` 中指定 `tileset_id` 的名称与 `@flags` uint16 掩码表。"""
    path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        "Tilesets.rvdata2",
        must_exist=True,
    )
    assert path is not None
    root, sr = _read_marshal_root(path)
    arr_node = _strip_wrappers(root, sr)
    if not (isinstance(arr_node, tuple) and arr_node and arr_node[0] == "ARRAY"):
        raise VxAceError("Tilesets.rvdata2 root is not an Array")

    items = arr_node[1]
    target_obj: Any = None

    # 优先按标准 1-indexed 下标定位
    if 0 <= tileset_id < len(items):
        cand = resolve_link(items[tileset_id], sr)
        if isinstance(cand, tuple) and cand and cand[0] == "OBJ":
            cand_id = unwrap_int(cand[2].get("@id"), sr)
            if cand_id is None or cand_id == tileset_id:
                target_obj = cand

    # 回退：遍历数组按 @id 精确匹配
    if target_obj is None:
        for item in items:
            cand = resolve_link(item, sr)
            if is_nil_node(cand) or not (isinstance(cand, tuple) and cand and cand[0] == "OBJ"):
                continue
            if unwrap_int(cand[2].get("@id"), sr) == tileset_id:
                target_obj = cand
                break

    if target_obj is None:
        raise VxAceError(f"Tileset {tileset_id} not found in Tilesets.rvdata2")

    ivars = target_obj[2]
    tileset_name = unwrap_str(ivars.get("@name"), sr)[0] or ""
    _, _, _, flags = _parse_rgss_table(
        ivars.get("@flags"),
        sr,
        signed=False,
        label=f"Tileset#{tileset_id}.@flags",
    )
    return tileset_name, flags


def _contains_any_keyword(text: str, keywords: tuple[str, ...]) -> bool:
    if not text:
        return False
    lowered = text.lower()
    return any(kw in lowered for kw in keywords)


def _is_relay_map_stub(
    resolved_game_dir: Path | None,
    resolved_data_dir: Path | None,
    map_id: int,
    *,
    has_multivolume: bool,
    transfer_volume_offset: int,
    candidate_target_id: int,
    cache: dict[int, bool],
) -> bool:
    """通用 Clean-Room 判定某地图是否为跨卷/变量中继桩地图（零硬编码游戏名或 ID）。

    判定依据（按缓存结果复用，单图最多读取一次 `@events`）：
    1. 目标图事件数为 0 且当前工程存在超 999 多卷地图（如由 RGSS3 脚本拦截跳转的中继空图）；
    2. 目标图仅有 1..3 个事件、包含变量传送（`code == 201, mode != 0`）且不含指向其他图的固定传送；
    3. 多卷工程中目标桩图文件缺失但候选变量目标位于另一卷且在 `map_names` 内。
    """
    cached = cache.get(map_id)
    if cached is not None:
        return cached

    cross_volume_hint = has_multivolume and (
        (transfer_volume_offset > 0 and candidate_target_id < 1000)
        or (transfer_volume_offset == 0 and candidate_target_id >= 1000)
    )
    if resolved_game_dir is None or resolved_data_dir is None:
        return cross_volume_hint

    try:
        map_path, _, _ = _resolve_safe_map_file(resolved_game_dir, resolved_data_dir, map_id)
    except FileNotFoundError:
        cache[map_id] = cross_volume_hint
        return cross_volume_hint
    except (ValueError, OSError, VxAceError):
        cache[map_id] = False
        return False

    try:
        root, sr = _read_marshal_root(map_path)
    except (OSError, VxAceError):
        cache[map_id] = False
        return False

    map_obj = _strip_wrappers(root, sr)
    if not (isinstance(map_obj, tuple) and map_obj and map_obj[0] == "OBJ"):
        cache[map_id] = False
        return False

    events_node = _strip_wrappers(map_obj[2].get("@events"), sr)
    if is_nil_node(events_node):
        res = bool(has_multivolume)
        cache[map_id] = res
        return res
    if not (isinstance(events_node, tuple) and events_node and events_node[0] == "HASH"):
        cache[map_id] = False
        return False

    ev_pairs = events_node[1]
    ev_count = len(ev_pairs)
    if ev_count == 0:
        res = bool(has_multivolume)
        cache[map_id] = res
        return res
    if ev_count > 3:
        cache[map_id] = False
        return False

    has_var_transfer = False
    has_other_fixed_transfer = False
    self_mod_id = map_id % 1000

    for _, raw_ev in ev_pairs:
        ev_obj = resolve_link(raw_ev, sr)
        if is_nil_node(ev_obj) or not (isinstance(ev_obj, tuple) and ev_obj and ev_obj[0] == "OBJ"):
            continue
        pages_node = _strip_wrappers(ev_obj[2].get("@pages"), sr)
        if not (isinstance(pages_node, tuple) and pages_node and pages_node[0] == "ARRAY"):
            continue
        for raw_page in pages_node[1]:
            page_obj = resolve_link(raw_page, sr)
            if is_nil_node(page_obj) or not (isinstance(page_obj, tuple) and page_obj[0] == "OBJ"):
                continue
            list_node = _strip_wrappers(page_obj[2].get("@list"), sr)
            if not (isinstance(list_node, tuple) and list_node and list_node[0] == "ARRAY"):
                continue
            for raw_cmd in list_node[1]:
                cmd_obj = resolve_link(raw_cmd, sr)
                if is_nil_node(cmd_obj) or not (isinstance(cmd_obj, tuple) and cmd_obj[0] == "OBJ"):
                    continue
                if unwrap_int(cmd_obj[2].get("@code"), sr) != 201:
                    continue
                p_node = _strip_wrappers(cmd_obj[2].get("@parameters"), sr)
                if not (isinstance(p_node, tuple) and p_node and p_node[0] == "ARRAY" and len(p_node[1]) >= 2):
                    continue
                mode = unwrap_int(p_node[1][0], sr)
                dest = unwrap_int(p_node[1][1], sr)
                if mode is not None and mode != 0:
                    has_var_transfer = True
                elif mode == 0 and dest is not None and dest not in (map_id, self_mod_id):
                    has_other_fixed_transfer = True

    res = has_var_transfer and not has_other_fixed_transfer
    cache[map_id] = res
    return res


def _parse_event_commands(
    pages_items: list[Any],
    sr: MarshalReader,
    map_names: dict[int, str],
    *,
    transfer_volume_offset: int = 0,
    resolved_game_dir: Path | None = None,
    resolved_data_dir: Path | None = None,
    relay_stub_cache: dict[int, bool] | None = None,
) -> tuple[
    tuple[VxAceTransfer, ...],
    tuple[int, ...],
    tuple[dict[str, Any], ...],
    tuple[dict[str, Any], ...],
    tuple[dict[str, Any], ...],
    set[str],
]:
    """扫描事件所有页的 `RPG::EventCommand` 列表，提取传送（含跨卷中继识别）/公共事件/开关变量与语义标签。"""
    transfers: list[VxAceTransfer] = []
    seen_transfers: set[tuple[Any, ...]] = set()
    common_events: list[int] = []
    seen_common: set[int] = set()
    sets_switches: list[dict[str, Any]] = []
    seen_switches: set[tuple[int, int, bool]] = set()
    sets_variables: list[dict[str, Any]] = []
    seen_variables: set[tuple[int, int, int, int, Any]] = set()
    sets_self_switches: list[dict[str, Any]] = []
    seen_self_switches: set[tuple[str, bool]] = set()
    cmd_tags: set[str] = set()
    has_reward = False
    has_self_switch = False
    has_multivolume = transfer_volume_offset > 0 or any(mid >= 1000 for mid in map_names)
    stub_cache = relay_stub_cache if relay_stub_cache is not None else {}

    for page_idx, raw_page in enumerate(pages_items, start=1):
        page_obj = resolve_link(raw_page, sr)
        if is_nil_node(page_obj) or not (isinstance(page_obj, tuple) and page_obj[0] == "OBJ"):
            continue
        list_node = _strip_wrappers(page_obj[2].get("@list"), sr)
        if not (isinstance(list_node, tuple) and list_node and list_node[0] == "ARRAY"):
            continue

        # 按缩进层级追踪同分支内紧临的「单变量赋合法地图 ID 常量」（用于识别跨卷中继传送）
        recent_map_var_by_indent: dict[int, tuple[int, int, int]] = {}

        for cmd_idx, raw_cmd in enumerate(list_node[1]):
            cmd_obj = resolve_link(raw_cmd, sr)
            if is_nil_node(cmd_obj) or not (isinstance(cmd_obj, tuple) and cmd_obj[0] == "OBJ"):
                continue
            cmd_ivars = cmd_obj[2]
            code = unwrap_int(cmd_ivars.get("@code"), sr)
            if code is None or code == 0:
                continue
            indent = unwrap_int(cmd_ivars.get("@indent"), sr)
            if indent is None:
                indent = 0
            for deeper in [lvl for lvl in recent_map_var_by_indent if lvl > indent]:
                del recent_map_var_by_indent[deeper]

            params_node = _strip_wrappers(cmd_ivars.get("@parameters"), sr)
            params: list[Any] = (
                params_node[1]
                if (isinstance(params_node, tuple) and params_node and params_node[0] == "ARRAY")
                else []
            )

            if code == 201 and len(params) >= 4:
                mode = unwrap_int(params[0], sr)
                p1 = unwrap_int(params[1], sr)
                p2 = unwrap_int(params[2], sr)
                p3 = unwrap_int(params[3], sr)
                direction = unwrap_int(params[4], sr) if len(params) >= 5 else 0
                if direction is None:
                    direction = 0
                if mode == 0 and p1 is not None and p2 is not None and p3 is not None:
                    resolved_target_id = (
                        p1 + transfer_volume_offset
                        if (transfer_volume_offset > 0 and 1 <= p1 < 1000)
                        else p1
                    )
                    relay_var_id: int | None = None
                    relay_target_map_id: int | None = None
                    relay_target_map_name = ""
                    recent = recent_map_var_by_indent.get(indent)
                    if recent is not None:
                        set_idx, cand_var_id, cand_map_id = recent
                        if (
                            cmd_idx - set_idx <= _RELAY_MAX_CMD_GAP
                            and cand_map_id != resolved_target_id
                            and cand_map_id != p1
                            and _is_relay_map_stub(
                                resolved_game_dir,
                                resolved_data_dir,
                                resolved_target_id,
                                has_multivolume=has_multivolume,
                                transfer_volume_offset=transfer_volume_offset,
                                candidate_target_id=cand_map_id,
                                cache=stub_cache,
                            )
                        ):
                            relay_var_id = cand_var_id
                            relay_target_map_id = cand_map_id
                            relay_target_map_name = map_names.get(cand_map_id, "")

                    key = (
                        False,
                        resolved_target_id,
                        p2,
                        p3,
                        direction,
                        relay_var_id,
                        relay_target_map_id,
                    )
                    if key not in seen_transfers:
                        seen_transfers.add(key)
                        transfers.append(
                            VxAceTransfer(
                                page=page_idx,
                                variable_based=False,
                                target_map_id=resolved_target_id,
                                target_map_name=map_names.get(resolved_target_id, ""),
                                target_x=p2,
                                target_y=p3,
                                direction=direction,
                                relay_var_id=relay_var_id,
                                relay_target_map_id=relay_target_map_id,
                                relay_target_map_name=relay_target_map_name,
                            )
                        )
                elif mode is not None and mode != 0:
                    key = (True, p1, p2, p3, direction)
                    if key not in seen_transfers:
                        seen_transfers.add(key)
                        transfers.append(
                            VxAceTransfer(
                                page=page_idx,
                                variable_based=True,
                                target_map_id=None,
                                target_map_name="",
                                target_x=None,
                                target_y=None,
                                direction=direction,
                                target_map_id_var=p1,
                                target_x_var=p2,
                                target_y_var=p3,
                            )
                        )
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("transfer")

            elif code == 117 and len(params) >= 1:
                ce_id = unwrap_int(params[0], sr)
                if ce_id is not None and ce_id not in seen_common:
                    seen_common.add(ce_id)
                    common_events.append(ce_id)
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("common_event")

            elif code == 121 and len(params) >= 3:
                s_id = unwrap_int(params[0], sr)
                e_id = unwrap_int(params[1], sr)
                raw_val = unwrap_int(params[2], sr)
                if s_id is not None and e_id is not None and raw_val is not None:
                    val = raw_val == 0
                    key = (s_id, e_id, val)
                    if key not in seen_switches:
                        seen_switches.add(key)
                        sets_switches.append({"start_id": s_id, "end_id": e_id, "value": val})

            elif code == 122 and len(params) >= 4:
                s_id = unwrap_int(params[0], sr)
                e_id = unwrap_int(params[1], sr)
                op = unwrap_int(params[2], sr)
                op_type = unwrap_int(params[3], sr)
                operand = unwrap_int(params[4], sr) if len(params) >= 5 else None
                if s_id is not None and e_id is not None and op is not None and op_type is not None:
                    key = (s_id, e_id, op, op_type, operand)
                    if key not in seen_variables:
                        seen_variables.add(key)
                        sets_variables.append(
                            {
                                "start_id": s_id,
                                "end_id": e_id,
                                "operation": op,
                                "operand_type": op_type,
                                "operand": operand,
                            }
                        )
                    if (
                        s_id == e_id
                        and op == 0
                        and op_type == 0
                        and operand is not None
                        and _MIN_MAP_ID <= operand <= _MAX_MAP_ID
                        and operand in map_names
                    ):
                        recent_map_var_by_indent[indent] = (cmd_idx, s_id, operand)

            elif code == 123 and len(params) >= 2:
                letter = unwrap_str(params[0], sr)[0] or ""
                raw_val = unwrap_int(params[1], sr)
                if letter and raw_val is not None:
                    val = raw_val == 0
                    key = (letter, val)
                    if key not in seen_self_switches:
                        seen_self_switches.add(key)
                        sets_self_switches.append({"key": letter, "value": val})
                    has_self_switch = True

            elif code == 125 and len(params) >= 1:
                # Change Gold: params[0] == 0 为增加
                if unwrap_int(params[0], sr) == 0:
                    has_reward = True
                    cmd_tags.add("reward")

            elif code in (126, 127, 128) and len(params) >= 2:
                # Change Items/Weapons/Armors: params[1] == 0 为增加
                if unwrap_int(params[1], sr) == 0:
                    has_reward = True
                    cmd_tags.add("reward")

            elif code == 314:
                cmd_tags.add("recovery")

            elif code == 301:
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("battle")

            elif code == 302:
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("shop")

            elif code == 352:
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("save_point")

            elif code in (101, 102):
                recent_map_var_by_indent.pop(indent, None)
                cmd_tags.add("dialogue")

            elif code in _RELAY_BRANCH_BREAK_CODES:
                recent_map_var_by_indent.pop(indent, None)

    if has_reward and has_self_switch:
        cmd_tags.add("chest")

    return (
        tuple(transfers),
        tuple(common_events),
        tuple(sets_switches),
        tuple(sets_variables),
        tuple(sets_self_switches),
        cmd_tags,
    )


def _parse_map_events(
    events_node: Any,
    sr: MarshalReader,
    map_names: dict[int, str],
    *,
    transfer_volume_offset: int = 0,
    resolved_game_dir: Path | None = None,
    resolved_data_dir: Path | None = None,
    relay_stub_cache: dict[int, bool] | None = None,
) -> tuple[tuple[VxAceMapEvent, ...], frozenset[tuple[int, int]], dict[tuple[int, int], tuple[int, ...]]]:
    """解析 `RPG::Map.@events` 哈希表，返回有序事件列表、阻挡坐标集与瓦片事件表。"""
    resolved = _strip_wrappers(events_node, sr)
    if is_nil_node(resolved):
        return (), frozenset(), {}
    if not (isinstance(resolved, tuple) and resolved and resolved[0] == "HASH"):
        raise VxAceError("RPG::Map.@events is not a Hash")

    stub_cache = relay_stub_cache if relay_stub_cache is not None else {}
    parsed_events: list[VxAceMapEvent] = []
    for k, v in resolved[1]:
        ev_obj = resolve_link(v, sr)
        if is_nil_node(ev_obj) or not (isinstance(ev_obj, tuple) and ev_obj[0] == "OBJ"):
            continue
        ivars = ev_obj[2]
        ev_id = unwrap_int(ivars.get("@id"), sr)
        if ev_id is None:
            ev_id = unwrap_int(k, sr)
        if ev_id is None:
            continue
        name = unwrap_str(ivars.get("@name"), sr)[0] or ""
        ex = unwrap_int(ivars.get("@x"), sr)
        ey = unwrap_int(ivars.get("@y"), sr)
        if ex is None or ey is None:
            continue

        pages_node = _strip_wrappers(ivars.get("@pages"), sr)
        pages_items: list[Any] = (
            pages_node[1]
            if (isinstance(pages_node, tuple) and pages_node and pages_node[0] == "ARRAY")
            else []
        )
        pages_count = len(pages_items)

        trigger: int | None = None
        priority_type: int | None = None
        through = False
        tile_id = 0
        character_name = ""
        has_adjacent_interact_page = False
        has_counter_interact_page = False

        for p_idx, raw_page in enumerate(pages_items):
            p_obj = resolve_link(raw_page, sr)
            if not (isinstance(p_obj, tuple) and p_obj and p_obj[0] == "OBJ"):
                continue
            p_ivars = p_obj[2]
            p_trig = unwrap_int(p_ivars.get("@trigger"), sr)
            p_prio = unwrap_int(p_ivars.get("@priority_type"), sr)
            if p_prio == 1 and p_trig in (0, 1, 2):
                has_adjacent_interact_page = True
                if p_trig == 0:
                    has_counter_interact_page = True
            if p_idx == 0:
                trigger = p_trig
                priority_type = p_prio
                through = bool(unwrap_bool(p_ivars.get("@through"), sr))
                graphic = resolve_link(p_ivars.get("@graphic"), sr)
                if isinstance(graphic, tuple) and graphic and graphic[0] == "OBJ":
                    g_ivars = graphic[2]
                    tile_id = unwrap_int(g_ivars.get("@tile_id"), sr) or 0
                    character_name = unwrap_str(g_ivars.get("@character_name"), sr)[0] or ""

        (
            transfers,
            common_events,
            sets_switches,
            sets_variables,
            sets_self_switches,
            tags,
        ) = _parse_event_commands(
            pages_items,
            sr,
            map_names,
            transfer_volume_offset=transfer_volume_offset,
            resolved_game_dir=resolved_game_dir,
            resolved_data_dir=resolved_data_dir,
            relay_stub_cache=stub_cache,
        )

        if trigger == 3:
            tags.add("autorun")
        elif trigger == 4:
            tags.add("parallel")
        elif trigger in (1, 2):
            tags.add("touch")

        if _contains_any_keyword(character_name, _CHEST_KEYWORDS) or _contains_any_keyword(name, _CHEST_KEYWORDS):
            tags.add("chest")
        if _contains_any_keyword(name, _RECOVERY_KEYWORDS):
            tags.add("recovery")
        if _contains_any_keyword(character_name, _FLAME_KEYWORDS) or _contains_any_keyword(name, _FLAME_KEYWORDS):
            tags.add("flame")
        if _contains_any_keyword(character_name, _CRYSTAL_KEYWORDS) or _contains_any_keyword(name, _CRYSTAL_KEYWORDS):
            tags.add("crystal")

        parsed_events.append(
            VxAceMapEvent(
                id=ev_id,
                name=name,
                x=ex,
                y=ey,
                pages_count=pages_count,
                trigger=trigger,
                priority_type=priority_type,
                through=through,
                tile_id=tile_id,
                character_name=character_name,
                transfers=transfers,
                common_events=common_events,
                sets_switches=sets_switches,
                sets_variables=sets_variables,
                sets_self_switches=sets_self_switches,
                tags=tuple(sorted(tags)),
                has_adjacent_interact_page=has_adjacent_interact_page,
                has_counter_interact_page=has_counter_interact_page,
            )
        )

    parsed_events.sort(key=lambda ev: ev.id)

    blocked: set[tuple[int, int]] = set()
    tile_events_map: dict[tuple[int, int], list[int]] = {}
    for ev in parsed_events:
        coord = (ev.x, ev.y)
        if ev.is_blocking:
            blocked.add(coord)
        if ev.is_tile_event:
            tile_events_map.setdefault(coord, []).append(ev.tile_id)

    tile_events_by_coord: dict[tuple[int, int], tuple[int, ...]] = {
        coord: tuple(tids) for coord, tids in tile_events_map.items()
    }
    return tuple(parsed_events), frozenset(blocked), tile_events_by_coord


def load_vxace_map(game_dir: str | Path, map_id: int) -> VxAceMapData:
    """只读加载 `Data/MapXXX.rvdata2`（自动兼容超 999 多卷 `Data/Map{''|div}/Data/MapYYY.rvdata2`）、`Data/Tilesets.rvdata2` 与可选 `MapInfos.rvdata2`。"""
    valid_map_id = _validate_map_id(map_id)
    resolved_game_dir, resolved_data_dir = _resolve_game_data_dir(game_dir)

    map_path, map_filename, transfer_volume_offset = _resolve_safe_map_file(
        resolved_game_dir,
        resolved_data_dir,
        valid_map_id,
    )

    root, sr = _read_marshal_root(map_path)
    map_obj = _strip_wrappers(root, sr)
    if not (isinstance(map_obj, tuple) and map_obj and map_obj[0] == "OBJ"):
        raise VxAceError(f"{map_filename} root is not an RPG::Map object")

    ivars = map_obj[2]
    width = unwrap_int(ivars.get("@width"), sr)
    height = unwrap_int(ivars.get("@height"), sr)
    tileset_id = unwrap_int(ivars.get("@tileset_id"), sr)
    scroll_type = unwrap_int(ivars.get("@scroll_type"), sr)
    if scroll_type is None:
        scroll_type = 0
    display_name = unwrap_str(ivars.get("@display_name"), sr)[0] or ""

    if width is None or width <= 0 or height is None or height <= 0:
        raise VxAceError(f"{map_filename} has invalid dimensions: width={width!r}, height={height!r}")
    if tileset_id is None or tileset_id <= 0:
        raise VxAceError(f"{map_filename} has invalid tileset_id: {tileset_id!r}")
    if scroll_type not in (0, 1, 2, 3):
        raise VxAceError(f"{map_filename} has unsupported scroll_type: {scroll_type!r}")

    xsize, ysize, zsize, tile_data = _parse_rgss_table(
        ivars.get("@data"),
        sr,
        signed=True,
        label=f"{map_filename}.@data",
    )
    if xsize != width or ysize != height or zsize < 1:
        raise VxAceError(
            f"{map_filename} @data Table dimensions ({xsize}, {ysize}, {zsize}) "
            f"do not match map size ({width}, {height})"
        )

    tileset_name, tileset_flags = _load_tileset_flags(
        resolved_game_dir,
        resolved_data_dir,
        tileset_id,
    )
    map_names = _load_map_names(resolved_game_dir, resolved_data_dir)
    events, blocked_coords, tile_events_by_coord = _parse_map_events(
        ivars.get("@events"),
        sr,
        map_names,
        transfer_volume_offset=transfer_volume_offset,
        resolved_game_dir=resolved_game_dir,
        resolved_data_dir=resolved_data_dir,
    )

    return VxAceMapData(
        map_id=valid_map_id,
        map_name=map_names.get(valid_map_id, ""),
        display_name=display_name,
        width=width,
        height=height,
        zsize=zsize,
        tileset_id=tileset_id,
        tileset_name=tileset_name,
        scroll_type=scroll_type,
        data=tile_data,
        tileset_flags=tileset_flags,
        events=events,
        blocked_coords=blocked_coords,
        tile_events_by_coord=tile_events_by_coord,
    )


# ---------------------------------------------------------------------------
# BFS 单源最短路、折线顶点与中文分步指令
# ---------------------------------------------------------------------------


def _bfs_reachable_tree(
    map_data: VxAceMapData,
    start: tuple[int, int],
    *,
    avoid_coords: frozenset[tuple[int, int]] = frozenset(),
) -> tuple[dict[tuple[int, int], int], dict[tuple[int, int], tuple[tuple[int, int], int]]]:
    """从 `start` 执行标准单源 BFS（仅扩展非阻挡可达格）。

    返回 `(dist, parent)`：
    - `dist[coord]` 为从 `start` 到 `coord` 的最短步数；
    - `parent[coord]` 为 `(prev_coord, step_direction)`。
    """
    if not map_data.is_valid(start[0], start[1]):
        return {}, {}

    dist: dict[tuple[int, int], int] = {start: 0}
    parent: dict[tuple[int, int], tuple[tuple[int, int], int]] = {}
    queue: deque[tuple[int, int]] = deque([start])

    while queue:
        cx, cy = queue.popleft()
        next_dist = dist[(cx, cy)] + 1
        for d in DIRECTIONS:
            if not map_data.can_step(cx, cy, d, avoid_coords=avoid_coords):
                continue
            nxt = map_data.step_coord(cx, cy, d)
            if nxt not in dist:
                dist[nxt] = next_dist
                parent[nxt] = ((cx, cy), d)
                queue.append(nxt)

    return dist, parent


def _compress_path_steps(
    start: tuple[int, int],
    step_chain: list[tuple[int, tuple[int, int]]],
) -> tuple[list[list[int]], list[list[int]], list[dict[str, Any]]]:
    """由 `(direction, next_coord)` 步进链构造 `path`、`vertices` 与中文 `segments`。"""
    path: list[list[int]] = [[start[0], start[1]]]
    vertices: list[list[int]] = [[start[0], start[1]]]
    segments: list[dict[str, Any]] = []

    if not step_chain:
        return path, vertices, segments

    cur_dir: int | None = None
    run_len = 0
    run_end: tuple[int, int] = start

    for d, coord in step_chain:
        path.append([coord[0], coord[1]])
        if d == cur_dir:
            run_len += 1
            run_end = coord
        else:
            if cur_dir is not None:
                end_pt = [run_end[0], run_end[1]]
                segments.append(
                    {
                        "direction": DIRECTION_LABEL_ZH[cur_dir],
                        "steps": run_len,
                        "to": end_pt,
                    }
                )
                vertices.append(end_pt)
            cur_dir = d
            run_len = 1
            run_end = coord

    if cur_dir is not None:
        end_pt = [run_end[0], run_end[1]]
        segments.append(
            {
                "direction": DIRECTION_LABEL_ZH[cur_dir],
                "steps": run_len,
                "to": end_pt,
            }
        )
        vertices.append(end_pt)

    return path, vertices, segments


def _goal_interaction_flags(
    map_data: VxAceMapData,
    goal: tuple[int, int],
) -> tuple[bool, bool]:
    """返回 `(has_adjacent_interact, has_counter_interact)`，仅对合法交互事件放行相邻/隔柜交互。"""
    has_adj = False
    has_ctr = False
    for ev in map_data.events:
        if ev.x == goal[0] and ev.y == goal[1]:
            if ev.is_adjacent_interactable:
                has_adj = True
            if ev.is_counter_interactable:
                has_ctr = True
    return has_adj, has_ctr


def _backtrack_walkable_route(
    start: tuple[int, int],
    target: tuple[int, int],
    parent: dict[tuple[int, int], tuple[tuple[int, int], int]],
) -> tuple[list[list[int]], list[list[int]], list[dict[str, Any]], int]:
    """沿 BFS `parent` 树回溯到可站立目标格 `target` 的真实步行路径。"""
    step_chain: list[tuple[int, tuple[int, int]]] = []
    cur = target
    while cur != start:
        prev_coord, step_dir = parent[cur]
        step_chain.append((step_dir, cur))
        cur = prev_coord
    step_chain.reverse()
    path, vertices, segments = _compress_path_steps(start, step_chain)
    return path, vertices, segments, len(step_chain)


def _reconstruct_route_from_tree(
    map_data: VxAceMapData,
    start: tuple[int, int],
    goal: tuple[int, int],
    dist: dict[tuple[int, int], int],
    parent: dict[tuple[int, int], tuple[tuple[int, int], int]],
    *,
    avoid_coords: frozenset[tuple[int, int]] = frozenset(),
    allow_goal_blocked: bool = True,
) -> dict[str, Any]:
    """基于已求得的 BFS 树精确重建 `start -> goal` 最短路（支持目标阻挡与墙面门/台座/柜台交互）。"""
    unreachable: dict[str, Any] = {
        "reachable": False,
        "start": [start[0], start[1]],
        "goal": [goal[0], goal[1]],
        "steps": None,
        "path": [],
        "vertices": [],
        "segments": [],
    }

    if not map_data.is_valid(start[0], start[1]) or not map_data.is_valid(goal[0], goal[1]):
        return unreachable

    if start == goal:
        return {
            "reachable": True,
            "start": [start[0], start[1]],
            "goal": [goal[0], goal[1]],
            "steps": 0,
            "path": [[start[0], start[1]]],
            "vertices": [[start[0], start[1]]],
            "segments": [],
        }

    # 1. 可直接踩入 / 同层阻挡事件落在可通行地面上（保留既有步数与路径契约）
    final_step: tuple[tuple[int, int], int] | None = None
    if goal in dist:
        final_step = parent[goal]
    elif allow_goal_blocked and goal in map_data.blocked_coords and goal not in avoid_coords:
        best_dist: int | None = None
        goal_exempt = frozenset((goal,))
        for d in DIRECTIONS:
            rev = REVERSE_DIRECTION[d]
            prev = map_data.step_coord(goal[0], goal[1], rev)
            if prev not in dist:
                continue
            if map_data.step_coord(prev[0], prev[1], d) != goal:
                continue
            if not map_data.can_step(
                prev[0],
                prev[1],
                d,
                ignore_event_coords=goal_exempt,
                avoid_coords=avoid_coords,
            ):
                continue
            cand_dist = dist[prev] + 1
            if best_dist is None or cand_dist < best_dist:
                best_dist = cand_dist
                final_step = (prev, d)

    if final_step is not None:
        step_chain: list[tuple[int, tuple[int, int]]] = [(final_step[1], goal)]
        cur = final_step[0]
        while cur != start:
            prev_coord, step_dir = parent[cur]
            step_chain.append((step_dir, cur))
            cur = prev_coord
        step_chain.reverse()

        path, vertices, segments = _compress_path_steps(start, step_chain)
        return {
            "reachable": True,
            "start": [start[0], start[1]],
            "goal": [goal[0], goal[1]],
            "steps": len(step_chain),
            "path": path,
            "vertices": vertices,
            "segments": segments,
        }

    # 2. 墙面门 / 台座火焰 / 柜台后 NPC：站在可达相邻格（或柜台前）面向目标交互，绝不放行普通无事件墙体
    if allow_goal_blocked and goal not in avoid_coords:
        has_adj, has_ctr = _goal_interaction_flags(map_data, goal)
        best_stand: tuple[tuple[int, int], int, str] | None = None
        best_stand_dist: int | None = None

        if has_adj:
            for d in DIRECTIONS:
                rev = REVERSE_DIRECTION[d]
                prev = map_data.step_coord(goal[0], goal[1], rev)
                if prev not in dist:
                    continue
                if map_data.step_coord(prev[0], prev[1], d) != goal:
                    continue
                if not map_data.check_passage(prev[0], prev[1], DIRECTION_BIT[d]):
                    continue
                cand_dist = dist[prev]
                if best_stand_dist is None or cand_dist < best_stand_dist:
                    best_stand_dist = cand_dist
                    best_stand = (prev, d, "adjacent")

        if best_stand is None and has_ctr:
            for d in DIRECTIONS:
                rev = REVERSE_DIRECTION[d]
                mid = map_data.step_coord(goal[0], goal[1], rev)
                if not map_data.is_valid(mid[0], mid[1]) or map_data.step_coord(mid[0], mid[1], d) != goal:
                    continue
                if not map_data.is_counter(mid[0], mid[1]):
                    continue
                prev = map_data.step_coord(mid[0], mid[1], rev)
                if prev not in dist or map_data.step_coord(prev[0], prev[1], d) != mid:
                    continue
                if not map_data.check_passage(prev[0], prev[1], DIRECTION_BIT[d]):
                    continue
                cand_dist = dist[prev]
                if best_stand_dist is None or cand_dist < best_stand_dist:
                    best_stand_dist = cand_dist
                    best_stand = (prev, d, "counter")

        if best_stand is not None:
            stand_pt, facing_dir, interact_mode = best_stand
            path, vertices, segments, steps = _backtrack_walkable_route(start, stand_pt, parent)
            return {
                "reachable": True,
                "start": [start[0], start[1]],
                "goal": [goal[0], goal[1]],
                "steps": steps,
                "path": path,
                "vertices": vertices,
                "segments": segments,
                "interact_mode": interact_mode,
                "interact_from": [stand_pt[0], stand_pt[1]],
                "facing": DIRECTION_LABEL_ZH[facing_dir],
                "facing_direction": facing_dir,
            }

    return unreachable


def find_shortest_path(
    map_data: VxAceMapData,
    start: tuple[int, int],
    goal: tuple[int, int],
    *,
    avoid_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    allow_goal_blocked: bool = True,
) -> dict[str, Any]:
    """求解从 `start` 到 `goal` 的 BFS 最短路，返回折线顶点与中文方向分步段。"""
    if not isinstance(map_data, VxAceMapData):
        raise TypeError(f"map_data must be a VxAceMapData instance, got {type(map_data).__name__}")
    if not isinstance(allow_goal_blocked, bool):
        raise ValueError(f"allow_goal_blocked must be bool, got {allow_goal_blocked!r}")

    sx, sy = _validate_coord(start, field="start")
    gx, gy = _validate_coord(goal, field="goal")
    avoid = _validate_coord_set(avoid_coords, field="avoid_coords")

    start_pt = (sx, sy)
    goal_pt = (gx, gy)
    if not map_data.is_valid(sx, sy) or not map_data.is_valid(gx, gy):
        return {
            "reachable": False,
            "start": [sx, sy],
            "goal": [gx, gy],
            "steps": None,
            "path": [],
            "vertices": [],
            "segments": [],
        }

    if start_pt == goal_pt:
        return {
            "reachable": True,
            "start": [sx, sy],
            "goal": [gx, gy],
            "steps": 0,
            "path": [[sx, sy]],
            "vertices": [[sx, sy]],
            "segments": [],
        }

    # 目标导向早停 BFS：命中 goal 立刻结束；若 allow_goal_blocked=True 仅在最终一步豁免 goal
    dist: dict[tuple[int, int], int] = {start_pt: 0}
    parent: dict[tuple[int, int], tuple[tuple[int, int], int]] = {}
    queue: deque[tuple[int, int]] = deque([start_pt])
    goal_exempt = frozenset((goal_pt,)) if (allow_goal_blocked and goal_pt in map_data.blocked_coords) else frozenset()

    while queue:
        cx, cy = queue.popleft()
        next_dist = dist[(cx, cy)] + 1
        for d in DIRECTIONS:
            nxt = map_data.step_coord(cx, cy, d)
            if nxt in dist:
                continue
            if nxt == goal_pt and goal_exempt:
                if map_data.can_step(cx, cy, d, ignore_event_coords=goal_exempt, avoid_coords=avoid):
                    dist[nxt] = next_dist
                    parent[nxt] = ((cx, cy), d)
                    return _reconstruct_route_from_tree(
                        map_data,
                        start_pt,
                        goal_pt,
                        dist,
                        parent,
                        avoid_coords=avoid,
                        allow_goal_blocked=allow_goal_blocked,
                    )
                continue

            if not map_data.can_step(cx, cy, d, avoid_coords=avoid):
                continue
            dist[nxt] = next_dist
            parent[nxt] = ((cx, cy), d)
            if nxt == goal_pt:
                return _reconstruct_route_from_tree(
                    map_data,
                    start_pt,
                    goal_pt,
                    dist,
                    parent,
                    avoid_coords=avoid,
                    allow_goal_blocked=allow_goal_blocked,
                )
            queue.append(nxt)

    if allow_goal_blocked and goal_pt not in avoid:
        return _reconstruct_route_from_tree(
            map_data,
            start_pt,
            goal_pt,
            dist,
            parent,
            avoid_coords=avoid,
            allow_goal_blocked=allow_goal_blocked,
        )

    return {
        "reachable": False,
        "start": [sx, sy],
        "goal": [gx, gy],
        "steps": None,
        "path": [],
        "vertices": [],
        "segments": [],
    }


def _is_notable_other_event(ev: VxAceMapEvent) -> bool:
    """判断非传送事件是否为值得汇总的关键交互/剧情/宝箱事件。"""
    if ev.transfers:
        return False
    if any(tag in _KEY_EVENT_TAGS for tag in ev.tags):
        return True
    if ev.sets_switches or ev.sets_variables or ev.sets_self_switches or ev.common_events:
        return True
    return False


def analyze_map_routes(
    game_dir: str | Path,
    map_id: int,
    start: tuple[int, int],
    *,
    goal: tuple[int, int] | None = None,
    max_transfer_routes: int = 16,
    avoid_coords: set[tuple[int, int]] | frozenset[tuple[int, int]] | None = None,
    allow_goal_blocked: bool = True,
) -> dict[str, Any]:
    """综合分析离线 VX Ace 地图通行度、起点可达域、传送出口路线与关键交互点。

    - 指定 `goal` 时：返回地图基本信息与 `start -> goal` 最短路（`route` 及快捷字段）。
    - 未指定 `goal` 时：返回地图基本信息、所有传送出口路线（含固定目标与变量传送标识，按可达+最短步数排序并按 `max_transfer_routes` 截断）
      及其他关键交互点（自动/接触/火焰/水晶/回复/宝箱等列表与分类统计）。
    """
    if not _is_int_strict(max_transfer_routes) or max_transfer_routes < 0:
        raise ValueError(f"max_transfer_routes must be a non-negative int, got {max_transfer_routes!r}")
    if not isinstance(allow_goal_blocked, bool):
        raise ValueError(f"allow_goal_blocked must be bool, got {allow_goal_blocked!r}")

    start_pt = _validate_coord(start, field="start")
    goal_pt = _validate_coord(goal, field="goal") if goal is not None else None
    avoid = _validate_coord_set(avoid_coords, field="avoid_coords")

    map_data = load_vxace_map(game_dir, map_id)
    dist, parent = _bfs_reachable_tree(map_data, start_pt, avoid_coords=avoid)

    base_info: dict[str, Any] = {
        "map_id": map_data.map_id,
        "map_name": map_data.map_name,
        "display_name": map_data.display_name,
        "width": map_data.width,
        "height": map_data.height,
        "scroll_type": map_data.scroll_type,
        "scroll_type_label": SCROLL_TYPE_LABELS.get(map_data.scroll_type, str(map_data.scroll_type)),
        "tileset_id": map_data.tileset_id,
        "tileset_name": map_data.tileset_name,
        "start": [start_pt[0], start_pt[1]],
        "start_valid": map_data.is_valid(start_pt[0], start_pt[1]),
        "reachable_tile_count": len(dist),
        "event_count": len(map_data.events),
    }

    if goal_pt is not None:
        route = _reconstruct_route_from_tree(
            map_data,
            start_pt,
            goal_pt,
            dist,
            parent,
            avoid_coords=avoid,
            allow_goal_blocked=allow_goal_blocked,
        )
        out: dict[str, Any] = {
            **base_info,
            "goal": [goal_pt[0], goal_pt[1]],
            "route": route,
            "reachable": route["reachable"],
            "steps": route["steps"],
            "path": route["path"],
            "vertices": route["vertices"],
            "segments": route["segments"],
        }
        for key in ("interact_mode", "interact_from", "facing", "facing_direction"):
            if key in route:
                out[key] = route[key]
        return out

    # 1. 汇总全部传送出口（code == 201，同时支持固定目标、跨卷中继目标与变量传送标识）
    transfer_entries: list[dict[str, Any]] = []
    for ev in map_data.events:
        if not ev.transfers:
            continue
        ev_route = _reconstruct_route_from_tree(
            map_data,
            start_pt,
            (ev.x, ev.y),
            dist,
            parent,
            avoid_coords=avoid,
            allow_goal_blocked=allow_goal_blocked,
        )
        trigger_label = EVENT_TRIGGER_LABELS.get(ev.trigger, "") if ev.trigger is not None else ""
        for tr in ev.transfers:
            entry: dict[str, Any] = {
                "event_id": ev.id,
                "event_name": ev.name,
                "x": ev.x,
                "y": ev.y,
                "page": tr.page,
                "trigger": ev.trigger,
                "trigger_label": trigger_label,
                "variable_based": tr.variable_based,
                "target_map_id": tr.target_map_id,
                "target_map_name": tr.target_map_name,
                "target_x": tr.target_x,
                "target_y": tr.target_y,
                "direction": tr.direction,
                "target_map_id_var": tr.target_map_id_var,
                "target_x_var": tr.target_x_var,
                "target_y_var": tr.target_y_var,
                "relay_var_id": tr.relay_var_id,
                "relay_target_map_id": tr.relay_target_map_id,
                "relay_target_map_name": tr.relay_target_map_name,
                "reachable": ev_route["reachable"],
                "steps": ev_route["steps"],
                "vertices": ev_route["vertices"],
                "segments": ev_route["segments"],
            }
            for key in ("interact_mode", "interact_from", "facing", "facing_direction"):
                if key in ev_route:
                    entry[key] = ev_route[key]
            transfer_entries.append(entry)

    transfer_entries.sort(
        key=lambda item: (
            0 if item["reachable"] else 1,
            item["steps"] if item["steps"] is not None else 1 << 30,
            item["event_id"],
            item["page"],
        )
    )
    transfers_total = len(transfer_entries)
    transfers_truncated = transfers_total > max_transfer_routes
    transfers_out = transfer_entries[:max_transfer_routes]

    # 2. 汇总其他关键交互点（自动/接触/火焰/水晶/回复/宝箱等）及分类计数
    other_events: list[dict[str, Any]] = []
    summary_counts: dict[str, int] = {
        "total": 0,
        "reachable": 0,
        "autorun": 0,
        "parallel": 0,
        "touch": 0,
        "chest": 0,
        "recovery": 0,
        "flame": 0,
        "crystal": 0,
        "shop": 0,
        "save_point": 0,
        "battle": 0,
        "reward": 0,
        "common_event": 0,
    }

    for ev in map_data.events:
        if not _is_notable_other_event(ev):
            continue
        ev_route = _reconstruct_route_from_tree(
            map_data,
            start_pt,
            (ev.x, ev.y),
            dist,
            parent,
            avoid_coords=avoid,
            allow_goal_blocked=allow_goal_blocked,
        )
        summary_counts["total"] += 1
        if ev_route["reachable"]:
            summary_counts["reachable"] += 1
        for tag in ev.tags:
            if tag in summary_counts:
                summary_counts[tag] += 1

        other_item: dict[str, Any] = {
            "event_id": ev.id,
            "name": ev.name,
            "x": ev.x,
            "y": ev.y,
            "pages_count": ev.pages_count,
            "trigger": ev.trigger,
            "trigger_label": EVENT_TRIGGER_LABELS.get(ev.trigger, "") if ev.trigger is not None else "",
            "priority_type": ev.priority_type,
            "through": ev.through,
            "character_name": ev.character_name,
            "tags": list(ev.tags),
            "common_events": list(ev.common_events),
            "sets_switches": [dict(item) for item in ev.sets_switches],
            "sets_variables": [dict(item) for item in ev.sets_variables],
            "reachable": ev_route["reachable"],
            "steps": ev_route["steps"],
        }
        for key in ("interact_mode", "interact_from", "facing", "facing_direction"):
            if key in ev_route:
                other_item[key] = ev_route[key]
        other_events.append(other_item)

    other_events.sort(
        key=lambda item: (
            0 if item["reachable"] else 1,
            item["steps"] if item["steps"] is not None else 1 << 30,
            item["event_id"],
        )
    )

    return {
        **base_info,
        "transfers_total": transfers_total,
        "transfers_truncated": transfers_truncated,
        "transfers": transfers_out,
        "other_events": other_events,
        "other_events_summary": summary_counts,
    }


__all__ = [
    "DIRECTIONS",
    "DIRECTION_BIT",
    "DIRECTION_DELTAS",
    "DIRECTION_LABEL_ZH",
    "EVENT_TRIGGER_LABELS",
    "REVERSE_DIRECTION",
    "SCROLL_TYPE_LABELS",
    "VxAceMapData",
    "VxAceMapEvent",
    "VxAceTransfer",
    "analyze_map_routes",
    "find_shortest_path",
    "load_vxace_map",
]
