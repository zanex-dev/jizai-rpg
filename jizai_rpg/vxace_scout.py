"""RPG Maker VX Ace（RGSS3 / `.rvdata2`）纯标准库高速只读事件侦察与有界多跳扫描引擎。

核心设计：
- **严格只读、零写盘、零第三方依赖**：仅复用 `marshal48` 与 `vxace_map` 的安全路径/图块/跨卷中继解析原语，
  顶层不导入 `jizaihou` 或 `vxace_live`；
- **有界多跳 BFS 扫描**：从起点地图沿传送出口（含已识别的跨卷中继目标 `relay_target_map_id`）展开，
  自动拦截超大世界图（`width * height > max_map_area`）与高扇出中转图（出口数 `> max_fanout`），防止日志爆炸；
- **事件全语义提取与实时进度评估**：提取每页 `@condition`、`code=111` 条件分支、`code=401` 对话、
  `code=102/402` 选项、`code=201` 传送、`code=117` 公共事件；自动联动 `System.rvdata2` 开关/变量名表，
  并在传入 `--save` 时直接标注各条件当前实值及是否满足；
- **大 `CommonEvents.rvdata2` 按需保护**：默认绝不读取 `CommonEvents.rvdata2`，仅在显式指定 `common_event_ids`
  时单次读取，并同时兼容标准 `@id` 与超 999 Mod 常见的数组下标定位（`@id == 0` 时按真实下标回退）。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from .marshal48 import (
    MarshalError,
    MarshalReader,
    is_nil_node,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_int,
    unwrap_scalar,
    unwrap_str,
)
from .vxace import VxAceError
from .vxace_map import (
    EVENT_TRIGGER_LABELS,
    _bfs_reachable_tree,
    _is_int_strict,
    _is_link_or_junction,
    _load_map_names,
    _parse_event_commands,
    _read_marshal_root,
    _reconstruct_route_from_tree,
    _resolve_game_data_dir,
    _resolve_safe_data_file,
    _resolve_safe_map_file,
    _strip_wrappers,
    _validate_coord,
    _validate_map_id,
    _validate_single_data_filename,
    load_vxace_map,
)

DEFAULT_SCOUT_DEPTH: int = 2
DEFAULT_MAX_FANOUT: int = 30
DEFAULT_MAX_MAPS: int = 40
DEFAULT_MAX_MAP_AREA: int = 40_000
_MAX_SCOUT_DEPTH: int = 10
_MAX_CE_ID: int = 100_000
_MAX_DIALOGUE_LINES_PER_PAGE: int = 40
_MAX_UNFILTERED_DIALOGUE_LINES: int = 12

_COMMON_EVENT_TRIGGER_LABELS: dict[int, str] = {
    0: "无(调用)",
    1: "自动执行",
    2: "并行处理",
}

_VAR_OP_LABELS: dict[int, str] = {
    0: "==",
    1: ">=",
    2: "<=",
    3: ">",
    4: "<",
    5: "!=",
}

_GOLD_OP_LABELS: dict[int, str] = {
    0: ">=",
    1: "<=",
    2: "<",
}

_SAVE_CONTENT_MARKERS: frozenset[str] = frozenset(
    {"party", "system", "actors", "switches", "variables", "map", "player"}
)


# ---------------------------------------------------------------------------
# 参数校验与通用解析辅助
# ---------------------------------------------------------------------------


def _normalize_queries(queries: Sequence[str] | str | None) -> tuple[str, ...]:
    if queries is None:
        return ()
    raw_items: list[str] = []
    if isinstance(queries, str):
        for seg in queries.replace("，", ",").split(","):
            clean = seg.strip()
            if clean:
                raw_items.append(clean)
    elif isinstance(queries, Iterable) and not isinstance(queries, (bytes, bytearray)):
        for item in queries:
            if not isinstance(item, str):
                raise ValueError(f"query keyword must be str, got {type(item).__name__}")
            for seg in item.replace("，", ",").split(","):
                clean = seg.strip()
                if clean:
                    raw_items.append(clean)
    else:
        raise ValueError(f"queries must be str or sequence of str, got {type(queries).__name__}")

    seen: set[str] = set()
    result: list[str] = []
    for kw in raw_items:
        folded = kw.casefold()
        if folded not in seen:
            seen.add(folded)
            result.append(kw)
    return tuple(result)


def _validate_ce_ids(ce_ids: Sequence[int] | None) -> tuple[int, ...]:
    if ce_ids is None:
        return ()
    if isinstance(ce_ids, (str, bytes, bytearray)):
        raise ValueError("common_event_ids must be a sequence of positive ints, not str/bytes")
    seen: set[int] = set()
    result: list[int] = []
    for raw in ce_ids:
        if not _is_int_strict(raw) or not (1 <= raw <= _MAX_CE_ID):
            raise ValueError(
                f"common event ID must be an int in 1..{_MAX_CE_ID}, got {raw!r}"
            )
        if raw not in seen:
            seen.add(raw)
            result.append(raw)
    return tuple(result)


def _hash_key_names(hash_node: Any, sr: MarshalReader) -> set[str]:
    node = _strip_wrappers(hash_node, sr)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return set()
    names: set[str] = set()
    for k, _ in node[1]:
        rk = resolve_link(k, sr)
        if isinstance(rk, tuple) and rk:
            if rk[0] == "SYM":
                names.add(rk[1])
            elif rk[0] in ("STR", "IVAR"):
                s = unwrap_str(rk, sr)[0]
                if s is not None:
                    names.add(s)
    return names


def _hash_lookup_key(hash_node: Any, key_name: str, sr: MarshalReader) -> Any:
    node = _strip_wrappers(hash_node, sr)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return None
    for k, v in node[1]:
        rk = resolve_link(k, sr)
        if isinstance(rk, tuple) and rk:
            if rk[0] == "SYM" and rk[1] == key_name:
                return v
            if rk[0] in ("STR", "IVAR") and unwrap_str(rk, sr)[0] == key_name:
                return v
    return None


# ---------------------------------------------------------------------------
# System / Items 名表与存档状态只读加载器
# ---------------------------------------------------------------------------


def _load_system_names(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
) -> tuple[dict[int, str], dict[int, str]]:
    """只读加载 `Data/System.rvdata2` 的开关与变量名表（缺失时返回空字典）。"""
    sys_path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        "System.rvdata2",
        must_exist=False,
    )
    if sys_path is None:
        return {}, {}
    try:
        root, sr = _read_marshal_root(sys_path)
    except (OSError, VxAceError):
        return {}, {}
    obj = _strip_wrappers(root, sr)
    if not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
        return {}, {}
    ivars = obj[2]

    def _extract_names(field: str) -> dict[int, str]:
        arr = _strip_wrappers(ivars.get(field), sr)
        out: dict[int, str] = {}
        if isinstance(arr, tuple) and arr and arr[0] == "ARRAY":
            for idx, elem in enumerate(arr[1]):
                if idx == 0:
                    continue
                text = unwrap_str(elem, sr)[0]
                if text:
                    out[idx] = text
        return out

    return _extract_names("@switches"), _extract_names("@variables")


def _load_item_names(
    resolved_game_dir: Path,
    resolved_data_dir: Path,
) -> dict[int, str]:
    """按需只读加载 `Data/Items.rvdata2` 物品名称映射。"""
    items_path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        "Items.rvdata2",
        must_exist=False,
    )
    if items_path is None:
        return {}
    try:
        root, sr = _read_marshal_root(items_path)
    except (OSError, VxAceError):
        return {}
    arr = _strip_wrappers(root, sr)
    if not (isinstance(arr, tuple) and arr and arr[0] == "ARRAY"):
        return {}
    out: dict[int, str] = {}
    for idx, elem in enumerate(arr[1]):
        if idx == 0:
            continue
        obj = resolve_link(elem, sr)
        if is_nil_node(obj) or not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
            continue
        iid = unwrap_int(obj[2].get("@id"), sr) or idx
        name = unwrap_str(obj[2].get("@name"), sr)[0] or ""
        if name:
            out[iid] = name
    return out


def _collect_safe_save_candidates(resolved_game_dir: Path) -> list[tuple[int, str, Path]]:
    """安全收集 `Save/` 与根目录下的非软链 `Save*.rvdata2`/`AutoSave*.rvdata2`，按 mtime 倒序排列。"""
    search_dirs: list[Path] = []
    save_subdir = resolved_game_dir / "Save"
    if not _is_link_or_junction(save_subdir) and save_subdir.exists():
        resolved_sub = save_subdir.resolve()
        if resolved_sub.is_dir() and resolved_sub.parent == resolved_game_dir:
            search_dirs.append(resolved_sub)
    search_dirs.append(resolved_game_dir)

    seen: set[Path] = set()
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
            if resolved_entry in seen or not resolved_entry.is_file():
                continue
            seen.add(resolved_entry)
            try:
                mtime_ns = resolved_entry.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime_ns, low, resolved_entry))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates


def _resolve_safe_save_path(resolved_game_dir: Path, save_spec: str) -> Path:
    """安全解析显式存档文件名（支持 `Save/` 与根目录布局，严禁路径穿越与符号链接）。"""
    clean = _validate_single_data_filename(save_spec)
    search_dirs: list[Path] = []
    save_subdir = resolved_game_dir / "Save"
    if not _is_link_or_junction(save_subdir) and save_subdir.exists():
        resolved_sub = save_subdir.resolve()
        if resolved_sub.is_dir() and resolved_sub.parent == resolved_game_dir:
            search_dirs.append(resolved_sub)
    search_dirs.append(resolved_game_dir)

    for directory in search_dirs:
        raw_cand = directory / clean
        if _is_link_or_junction(raw_cand):
            raise ValueError(f"Save file must not be a symlink or junction: {clean!r}")
        if not raw_cand.exists():
            continue
        resolved_cand = raw_cand.resolve()
        if resolved_cand.parent != directory or not resolved_cand.is_relative_to(resolved_game_dir):
            raise ValueError(f"Save file escapes game_dir: {clean!r}")
        if not resolved_cand.is_file():
            raise ValueError(f"Save path is not a regular file: {clean!r}")
        return resolved_cand

    raise FileNotFoundError(f"Save file not found: {clean!r}")


def _extract_save_state_from_file(save_path: Path) -> dict[str, Any]:
    """从单个 `.rvdata2` 存档提取开关、变量、独立开关、物品计数、在队角色与金币快照。"""
    try:
        chunks = parse_all_chunks(save_path.read_bytes())
    except MarshalError as exc:
        raise VxAceError(f"Failed to parse save file {save_path.name!r}: {exc}") from exc

    best: tuple[Any, MarshalReader] | None = None
    best_score = 0
    for _, root, sr in chunks:
        score = len(_hash_key_names(root, sr) & _SAVE_CONTENT_MARKERS)
        if score > best_score:
            best_score = score
            best = (root, sr)
    if best is None:
        raise VxAceError(f"Save file {save_path.name!r} does not contain recognizable VX Ace contents")

    contents_hash, sr = best

    def _get_obj(key: str) -> Any:
        obj = resolve_link(_hash_lookup_key(contents_hash, key, sr), sr)
        if isinstance(obj, tuple) and obj and obj[0] == "OBJ":
            return obj
        return None

    switches: dict[int, bool] = {}
    sw_obj = _get_obj("switches")
    if sw_obj is not None:
        dn = _strip_wrappers(sw_obj[2].get("@data"), sr)
        if isinstance(dn, tuple) and dn:
            if dn[0] == "ARRAY":
                for idx, elem in enumerate(dn[1]):
                    if idx > 0:
                        switches[idx] = bool(unwrap_bool(elem, sr))
            elif dn[0] == "HASH":
                for k, v in dn[1]:
                    sid = unwrap_int(k, sr)
                    if sid is not None and sid > 0:
                        switches[sid] = bool(unwrap_bool(v, sr))

    variables: dict[int, Any] = {}
    var_obj = _get_obj("variables")
    if var_obj is not None:
        dn = _strip_wrappers(var_obj[2].get("@data"), sr)
        if isinstance(dn, tuple) and dn:
            if dn[0] == "ARRAY":
                for idx, elem in enumerate(dn[1]):
                    if idx > 0:
                        val = unwrap_scalar(elem, sr)
                        variables[idx] = 0 if val is None else val
            elif dn[0] == "HASH":
                for k, v in dn[1]:
                    vid = unwrap_int(k, sr)
                    if vid is not None and vid > 0:
                        val = unwrap_scalar(v, sr)
                        variables[vid] = 0 if val is None else val

    self_switches: dict[tuple[int, int, str], bool] = {}
    ss_obj = _get_obj("self_switches")
    if ss_obj is not None:
        dn = _strip_wrappers(ss_obj[2].get("@data"), sr)
        if isinstance(dn, tuple) and dn and dn[0] == "HASH":
            for k, v in dn[1]:
                rk = _strip_wrappers(k, sr)
                if isinstance(rk, tuple) and rk and rk[0] == "ARRAY" and len(rk[1]) == 3:
                    mid = unwrap_int(rk[1][0], sr)
                    eid = unwrap_int(rk[1][1], sr)
                    ch = unwrap_str(rk[1][2], sr)[0]
                    if mid is not None and eid is not None and ch:
                        self_switches[(mid, eid, ch)] = bool(unwrap_bool(v, sr))

    items: dict[int, int] = {}
    party_actor_ids: list[int] = []
    gold: int | None = None
    party_obj = _get_obj("party")
    if party_obj is not None:
        gold = unwrap_int(party_obj[2].get("@gold"), sr)
        pa_node = _strip_wrappers(party_obj[2].get("@actors"), sr)
        if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "OBJ":
            pa_node = _strip_wrappers(pa_node[2].get("@data"), sr)
        if isinstance(pa_node, tuple) and pa_node and pa_node[0] == "ARRAY":
            for elem in pa_node[1]:
                aid = unwrap_int(elem, sr)
                if aid is not None:
                    party_actor_ids.append(aid)

        items_node = _strip_wrappers(party_obj[2].get("@items"), sr)
        if isinstance(items_node, tuple) and items_node:
            if items_node[0] == "HASH":
                for k, v in items_node[1]:
                    iid = unwrap_int(k, sr)
                    if iid is None or iid <= 0:
                        continue
                    rv = resolve_link(v, sr)
                    if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                        cnt = unwrap_int(rv[2].get("@item_number"), sr) or 0
                    else:
                        cnt = unwrap_int(rv, sr) or 0
                    items[iid] = cnt
            elif items_node[0] == "ARRAY":
                for idx, elem in enumerate(items_node[1]):
                    rv = resolve_link(elem, sr)
                    if is_nil_node(rv):
                        continue
                    if isinstance(rv, tuple) and rv and rv[0] == "OBJ" and "@item_number" in rv[2]:
                        explicit_id = unwrap_int(rv[2].get("@item_id"), sr) or unwrap_int(rv[2].get("@id"), sr)
                        iid = explicit_id if (explicit_id is not None and explicit_id > 0) else idx
                        if iid > 0:
                            items[iid] = unwrap_int(rv[2].get("@item_number"), sr) or 0
                    elif idx > 0:
                        cnt = unwrap_int(rv, sr)
                        if cnt is not None:
                            items[idx] = cnt

    return {
        "save_name": save_path.name,
        "save_path": str(save_path),
        "switches": switches,
        "variables": variables,
        "self_switches": self_switches,
        "items": items,
        "party_actor_ids": party_actor_ids,
        "gold": gold,
    }


def _load_save_state(resolved_game_dir: Path, save_spec: str | None) -> dict[str, Any] | None:
    if save_spec is None:
        return None
    if not isinstance(save_spec, str) or not save_spec.strip():
        raise ValueError(f"save must be 'auto' or a .rvdata2 filename, got {save_spec!r}")
    spec = save_spec.strip()
    if spec.lower() == "auto":
        candidates = _collect_safe_save_candidates(resolved_game_dir)
        for _, _, cand_path in candidates:
            try:
                return _extract_save_state_from_file(cand_path)
            except (OSError, VxAceError, ValueError):
                continue
        return None
    target_path = _resolve_safe_save_path(resolved_game_dir, spec)
    return _extract_save_state_from_file(target_path)


# ---------------------------------------------------------------------------
# 条件提取与实时存档求值
# ---------------------------------------------------------------------------


def _eval_numeric_op(lhs: Any, op: str, rhs: Any) -> bool | None:
    if isinstance(lhs, bool) or isinstance(rhs, bool):
        return None
    if not isinstance(lhs, (int, float)) or not isinstance(rhs, (int, float)):
        if op == "==":
            return lhs == rhs
        if op == "!=":
            return lhs != rhs
        return None
    if op == "==":
        return lhs == rhs
    if op == ">=":
        return lhs >= rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">":
        return lhs > rhs
    if op == "<":
        return lhs < rhs
    if op == "!=":
        return lhs != rhs
    return None


def _build_condition_entry(
    *,
    source: str,
    kind: str,
    cond_id: Any,
    op: str,
    expected: Any,
    sw_names: dict[int, str],
    var_names: dict[int, str],
    item_names_loader: Any,
    save_state: dict[str, Any] | None,
    map_id: int | None = None,
    event_id: int | None = None,
    rhs_var_id: int | None = None,
) -> dict[str, Any]:
    name = ""
    current: Any = None
    satisfied: bool | None = None
    summary = ""

    if kind == "switch":
        sid = int(cond_id)
        name = sw_names.get(sid, "")
        label = f"SW[{sid}:{name}]" if name else f"SW[{sid}]"
        exp_bool = bool(expected)
        exp_str = "ON" if exp_bool else "OFF"
        if save_state is not None:
            current = bool(save_state["switches"].get(sid, False))
            satisfied = current is exp_bool
            cur_str = "ON" if current else "OFF"
            sat_str = "满足" if satisfied else "不满足"
            summary = f"{label}={cur_str} ({exp_str} {sat_str})"
        else:
            summary = f"{label}=={exp_str}"

    elif kind == "variable":
        vid = int(cond_id)
        name = var_names.get(vid, "")
        label = f"VAR[{vid}:{name}]" if name else f"VAR[{vid}]"
        if rhs_var_id is not None:
            rname = var_names.get(rhs_var_id, "")
            rhs_label = f"VAR[{rhs_var_id}:{rname}]" if rname else f"VAR[{rhs_var_id}]"
            if save_state is not None:
                current = save_state["variables"].get(vid, 0)
                rhs_val = save_state["variables"].get(rhs_var_id, 0)
                satisfied = _eval_numeric_op(current, op, rhs_val)
                sat_str = "" if satisfied is None else (" 满足" if satisfied else " 不满足")
                summary = f"{label}={current} ({op}{rhs_label}={rhs_val}{sat_str})"
            else:
                summary = f"{label} {op} {rhs_label}"
        else:
            if save_state is not None:
                current = save_state["variables"].get(vid, 0)
                satisfied = _eval_numeric_op(current, op, expected)
                sat_str = "" if satisfied is None else (" 满足" if satisfied else " 不满足")
                summary = f"{label}={current} ({op}{expected}{sat_str})"
            else:
                summary = f"{label} {op} {expected}"

    elif kind == "self_switch":
        ch = str(cond_id)
        label = f"SELF[{ch}]"
        exp_bool = bool(expected)
        exp_str = "ON" if exp_bool else "OFF"
        if save_state is not None and map_id is not None and event_id is not None:
            current = bool(save_state["self_switches"].get((map_id, event_id, ch), False))
            satisfied = current is exp_bool
            cur_str = "ON" if current else "OFF"
            sat_str = "满足" if satisfied else "不满足"
            summary = f"{label}={cur_str} ({exp_str} {sat_str})"
        else:
            summary = f"{label}=={exp_str}"

    elif kind == "item":
        iid = int(cond_id)
        item_names = item_names_loader()
        name = item_names.get(iid, "")
        label = f"ITEM[{iid}:{name}]" if name else f"ITEM[{iid}]"
        if save_state is not None:
            current = int(save_state["items"].get(iid, 0))
            satisfied = current > 0
            sat_str = "满足" if satisfied else "不满足"
            summary = f"{label}={current} (持有 {sat_str})"
        else:
            summary = f"持有 {label}"

    elif kind == "actor":
        aid = int(cond_id)
        label = f"ACTOR[{aid}]"
        if op == "in_party":
            if save_state is not None:
                current = aid in save_state["party_actor_ids"]
                satisfied = current
                sat_str = "满足" if satisfied else "不满足"
                summary = f"{label} ({'在队' if current else '不在队'} {sat_str})"
            else:
                summary = f"{label} 在队"
        else:
            summary = f"{label} {op} {expected}"

    elif kind == "gold":
        if save_state is not None and save_state["gold"] is not None:
            current = save_state["gold"]
            satisfied = _eval_numeric_op(current, op, expected)
            sat_str = "" if satisfied is None else (" 满足" if satisfied else " 不满足")
            summary = f"GOLD={current} ({op}{expected}{sat_str})"
        else:
            summary = f"GOLD {op} {expected}"

    elif kind == "script":
        summary = f"SCRIPT[{expected}]"

    else:
        summary = f"{kind}({cond_id}) {op} {expected}"

    entry: dict[str, Any] = {
        "source": source,
        "kind": kind,
        "id": cond_id,
        "name": name,
        "op": op,
        "expected": expected,
        "summary": summary,
    }
    if rhs_var_id is not None:
        entry["rhs_var_id"] = rhs_var_id
    if save_state is not None:
        entry["current"] = current
        entry["satisfied"] = satisfied
    return entry


def _extract_page_conditions(
    page_ivars: dict[str, Any],
    sr: MarshalReader,
    *,
    sw_names: dict[int, str],
    var_names: dict[int, str],
    item_names_loader: Any,
    save_state: dict[str, Any] | None,
    map_id: int,
    event_id: int,
) -> list[dict[str, Any]]:
    cond_obj = resolve_link(page_ivars.get("@condition"), sr)
    if is_nil_node(cond_obj) or not (isinstance(cond_obj, tuple) and cond_obj and cond_obj[0] == "OBJ"):
        return []
    ci = cond_obj[2]
    out: list[dict[str, Any]] = []

    if unwrap_bool(ci.get("@switch1_valid"), sr) is True:
        sid = unwrap_int(ci.get("@switch1_id"), sr)
        if sid is not None and sid > 0:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="switch",
                    cond_id=sid,
                    op="==",
                    expected=True,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    if unwrap_bool(ci.get("@switch2_valid"), sr) is True:
        sid = unwrap_int(ci.get("@switch2_id"), sr)
        if sid is not None and sid > 0:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="switch",
                    cond_id=sid,
                    op="==",
                    expected=True,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    if unwrap_bool(ci.get("@variable_valid"), sr) is True:
        vid = unwrap_int(ci.get("@variable_id"), sr)
        vval = unwrap_int(ci.get("@variable_value"), sr)
        if vid is not None and vid > 0 and vval is not None:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="variable",
                    cond_id=vid,
                    op=">=",
                    expected=vval,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    if unwrap_bool(ci.get("@self_switch_valid"), sr) is True:
        ch = unwrap_str(ci.get("@self_switch_ch"), sr)[0] or ""
        if ch:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="self_switch",
                    cond_id=ch,
                    op="==",
                    expected=True,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    if unwrap_bool(ci.get("@item_valid"), sr) is True:
        iid = unwrap_int(ci.get("@item_id"), sr)
        if iid is not None and iid > 0:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="item",
                    cond_id=iid,
                    op="has",
                    expected=True,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    if unwrap_bool(ci.get("@actor_valid"), sr) is True:
        aid = unwrap_int(ci.get("@actor_id"), sr)
        if aid is not None and aid > 0:
            out.append(
                _build_condition_entry(
                    source="page",
                    kind="actor",
                    cond_id=aid,
                    op="in_party",
                    expected=True,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=item_names_loader,
                    save_state=save_state,
                    map_id=map_id,
                    event_id=event_id,
                )
            )
    return out


def _parse_branch_command(
    params: list[Any],
    sr: MarshalReader,
    *,
    sw_names: dict[int, str],
    var_names: dict[int, str],
    item_names_loader: Any,
    save_state: dict[str, Any] | None,
    map_id: int | None = None,
    event_id: int | None = None,
) -> dict[str, Any] | None:
    if not params:
        return None
    ctype = unwrap_int(params[0], sr)
    if ctype == 0 and len(params) >= 3:
        sid = unwrap_int(params[1], sr)
        raw_exp = unwrap_int(params[2], sr)
        if sid is None or raw_exp is None:
            return None
        return _build_condition_entry(
            source="branch",
            kind="switch",
            cond_id=sid,
            op="==",
            expected=(raw_exp == 0),
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 1 and len(params) >= 5:
        vid = unwrap_int(params[1], sr)
        rhs_mode = unwrap_int(params[2], sr)
        rhs_raw = unwrap_int(params[3], sr)
        op_code = unwrap_int(params[4], sr)
        if vid is None or rhs_mode is None or rhs_raw is None or op_code is None:
            return None
        op_str = _VAR_OP_LABELS.get(op_code, f"op{op_code}")
        return _build_condition_entry(
            source="branch",
            kind="variable",
            cond_id=vid,
            op=op_str,
            expected=None if rhs_mode == 1 else rhs_raw,
            rhs_var_id=rhs_raw if rhs_mode == 1 else None,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 2 and len(params) >= 3:
        ch = unwrap_str(params[1], sr)[0] or ""
        raw_exp = unwrap_int(params[2], sr)
        if not ch or raw_exp is None:
            return None
        return _build_condition_entry(
            source="branch",
            kind="self_switch",
            cond_id=ch,
            op="==",
            expected=(raw_exp == 0),
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 4 and len(params) >= 3:
        aid = unwrap_int(params[1], sr)
        sub = unwrap_int(params[2], sr)
        if aid is None or sub is None:
            return None
        if sub == 0:
            return _build_condition_entry(
                source="branch",
                kind="actor",
                cond_id=aid,
                op="in_party",
                expected=True,
                sw_names=sw_names,
                var_names=var_names,
                item_names_loader=item_names_loader,
                save_state=save_state,
                map_id=map_id,
                event_id=event_id,
            )
        extra = unwrap_scalar(params[3], sr) if len(params) >= 4 else None
        return _build_condition_entry(
            source="branch",
            kind="actor",
            cond_id=aid,
            op=f"sub{sub}",
            expected=extra,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 7 and len(params) >= 3:
        amount = unwrap_int(params[1], sr)
        op_code = unwrap_int(params[2], sr)
        if amount is None or op_code is None:
            return None
        return _build_condition_entry(
            source="branch",
            kind="gold",
            cond_id="gold",
            op=_GOLD_OP_LABELS.get(op_code, f"op{op_code}"),
            expected=amount,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 8 and len(params) >= 2:
        iid = unwrap_int(params[1], sr)
        if iid is None:
            return None
        return _build_condition_entry(
            source="branch",
            kind="item",
            cond_id=iid,
            op="has",
            expected=True,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    if ctype == 12 and len(params) >= 2:
        script_text = unwrap_str(params[1], sr)[0] or ""
        if not script_text:
            return None
        return _build_condition_entry(
            source="branch",
            kind="script",
            cond_id="script",
            op="eval",
            expected=script_text,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
            map_id=map_id,
            event_id=event_id,
        )
    return None


def _extract_command_semantics(
    list_items: list[Any],
    sr: MarshalReader,
    *,
    sw_names: dict[int, str],
    var_names: dict[int, str],
    item_names_loader: Any,
    save_state: dict[str, Any] | None,
    map_id: int | None = None,
    event_id: int | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """提取单个指令流中的条件分支（111）、对话文本（401）与选项（102/402）。"""
    branches: list[dict[str, Any]] = []
    seen_branch_keys: set[tuple[Any, ...]] = set()
    dialogues: list[str] = []
    choices: list[str] = []
    seen_choices: set[str] = set()

    for raw_cmd in list_items:
        cmd_obj = resolve_link(raw_cmd, sr)
        if is_nil_node(cmd_obj) or not (isinstance(cmd_obj, tuple) and cmd_obj and cmd_obj[0] == "OBJ"):
            continue
        code = unwrap_int(cmd_obj[2].get("@code"), sr)
        if code is None or code == 0:
            continue
        p_node = _strip_wrappers(cmd_obj[2].get("@parameters"), sr)
        params: list[Any] = (
            p_node[1]
            if (isinstance(p_node, tuple) and p_node and p_node[0] == "ARRAY")
            else []
        )

        if code == 111:
            branch = _parse_branch_command(
                params,
                sr,
                sw_names=sw_names,
                var_names=var_names,
                item_names_loader=item_names_loader,
                save_state=save_state,
                map_id=map_id,
                event_id=event_id,
            )
            if branch is not None:
                bkey = (
                    branch["kind"],
                    branch["id"],
                    branch["op"],
                    branch["expected"],
                    branch.get("rhs_var_id"),
                )
                if bkey not in seen_branch_keys:
                    seen_branch_keys.add(bkey)
                    branches.append(branch)

        elif code == 401 and params:
            line = unwrap_str(params[0], sr)[0]
            if line:
                dialogues.append(line)

        elif code == 102 and params:
            c_node = _strip_wrappers(params[0], sr)
            if isinstance(c_node, tuple) and c_node and c_node[0] == "ARRAY":
                for elem in c_node[1]:
                    ctext = unwrap_str(elem, sr)[0]
                    if ctext and ctext not in seen_choices:
                        seen_choices.add(ctext)
                        choices.append(ctext)

        elif code == 402 and len(params) >= 2:
            ctext = unwrap_str(params[1], sr)[0]
            if ctext and ctext not in seen_choices:
                seen_choices.add(ctext)
                choices.append(ctext)

    return branches, dialogues, choices


# ---------------------------------------------------------------------------
# 单图事件全语义提取与关键词匹配
# ---------------------------------------------------------------------------


def _match_keywords(texts: Iterable[str], query_pairs: tuple[tuple[str, str], ...]) -> list[str]:
    if not query_pairs:
        return []
    combined = "\n".join(t for t in texts if t).casefold()
    if not combined:
        return []
    return [orig for orig, folded in query_pairs if folded in combined]


def _select_dialogue_preview(
    dialogues: list[str],
    query_pairs: tuple[tuple[str, str], ...],
) -> tuple[list[str], list[str]]:
    """返回 `(dialogues_preview, matched_dialogue_lines)`，避免超长剧情对话造成日志膨胀。"""
    if not dialogues:
        return [], []
    if query_pairs:
        matched_lines: list[str] = []
        matched_indices: set[int] = set()
        for idx, line in enumerate(dialogues):
            low = line.casefold()
            if any(folded in low for _, folded in query_pairs):
                matched_lines.append(line)
                for near in range(max(0, idx - 1), min(len(dialogues), idx + 2)):
                    matched_indices.add(near)
        if matched_indices:
            preview = [dialogues[i] for i in sorted(matched_indices)[:_MAX_DIALOGUE_LINES_PER_PAGE]]
        else:
            preview = dialogues[:_MAX_UNFILTERED_DIALOGUE_LINES]
        return preview, matched_lines[:_MAX_DIALOGUE_LINES_PER_PAGE]
    return dialogues[:_MAX_UNFILTERED_DIALOGUE_LINES], []


def _extract_map_scout_events(
    *,
    resolved_game_dir: Path,
    resolved_data_dir: Path,
    map_id: int,
    map_names: dict[int, str],
    sw_names: dict[int, str],
    var_names: dict[int, str],
    item_names_loader: Any,
    save_state: dict[str, Any] | None,
    query_pairs: tuple[tuple[str, str], ...],
    relay_stub_cache: dict[int, bool],
    max_map_area: int,
    allow_skip_large: bool,
) -> dict[str, Any]:
    """轻量读取单张地图的 `@width`/`@height`/`@display_name`/`@events` 并完成语义提取。"""
    map_path, map_label, transfer_volume_offset = _resolve_safe_map_file(
        resolved_game_dir,
        resolved_data_dir,
        map_id,
    )
    root, sr = _read_marshal_root(map_path)
    map_obj = _strip_wrappers(root, sr)
    if not (isinstance(map_obj, tuple) and map_obj and map_obj[0] == "OBJ"):
        raise VxAceError(f"{map_label} root is not an RPG::Map object")

    ivars = map_obj[2]
    width = unwrap_int(ivars.get("@width"), sr) or 0
    height = unwrap_int(ivars.get("@height"), sr) or 0
    display_name = unwrap_str(ivars.get("@display_name"), sr)[0] or ""
    map_name = map_names.get(map_id, "")
    area = width * height
    map_name_hits = _match_keywords((map_name, display_name), query_pairs)

    if allow_skip_large and area > max_map_area:
        return {
            "map_id": map_id,
            "map_name": map_name,
            "display_name": display_name,
            "width": width,
            "height": height,
            "area": area,
            "event_count": None,
            "skipped": True,
            "skip_reason": "large_map",
            "map_name_matched_keywords": map_name_hits,
            "outgoing_transfers": [],
            "events": [],
        }

    events_node = _strip_wrappers(ivars.get("@events"), sr)
    ev_pairs: list[tuple[Any, Any]] = []
    if not is_nil_node(events_node):
        if not (isinstance(events_node, tuple) and events_node and events_node[0] == "HASH"):
            raise VxAceError(f"{map_label} @events is not a Hash")
        ev_pairs = events_node[1]

    extracted_events: list[dict[str, Any]] = []
    outgoing_by_target: dict[int, dict[str, Any]] = {}
    total_events = 0

    for k, v in ev_pairs:
        ev_obj = resolve_link(v, sr)
        if is_nil_node(ev_obj) or not (isinstance(ev_obj, tuple) and ev_obj and ev_obj[0] == "OBJ"):
            continue
        ev_ivars = ev_obj[2]
        ev_id = unwrap_int(ev_ivars.get("@id"), sr)
        if ev_id is None:
            ev_id = unwrap_int(k, sr)
        if ev_id is None:
            continue
        ev_name = unwrap_str(ev_ivars.get("@name"), sr)[0] or ""
        ex = unwrap_int(ev_ivars.get("@x"), sr)
        ey = unwrap_int(ev_ivars.get("@y"), sr)
        if ex is None or ey is None:
            continue
        total_events += 1

        pages_node = _strip_wrappers(ev_ivars.get("@pages"), sr)
        pages_items: list[Any] = (
            pages_node[1]
            if (isinstance(pages_node, tuple) and pages_node and pages_node[0] == "ARRAY")
            else []
        )

        page_records: list[dict[str, Any]] = []
        event_hit_keywords: list[str] = []
        event_hit_seen: set[str] = set()
        event_hit_fields: list[str] = []
        event_hit_fields_seen: set[str] = set()

        def _add_hits(field_name: str, hits: list[str]) -> None:
            if not hits:
                return
            if field_name not in event_hit_fields_seen:
                event_hit_fields_seen.add(field_name)
                event_hit_fields.append(field_name)
            for kw in hits:
                if kw not in event_hit_seen:
                    event_hit_seen.add(kw)
                    event_hit_keywords.append(kw)

        _add_hits("event_name", _match_keywords((ev_name,), query_pairs))

        has_notable_content = False

        for page_idx, raw_page in enumerate(pages_items, start=1):
            page_obj = resolve_link(raw_page, sr)
            if is_nil_node(page_obj) or not (isinstance(page_obj, tuple) and page_obj and page_obj[0] == "OBJ"):
                continue
            p_ivars = page_obj[2]
            trigger = unwrap_int(p_ivars.get("@trigger"), sr)
            priority_type = unwrap_int(p_ivars.get("@priority_type"), sr)
            through = bool(unwrap_bool(p_ivars.get("@through"), sr))
            tile_id = 0
            character_name = ""
            graphic = resolve_link(p_ivars.get("@graphic"), sr)
            if isinstance(graphic, tuple) and graphic and graphic[0] == "OBJ":
                tile_id = unwrap_int(graphic[2].get("@tile_id"), sr) or 0
                character_name = unwrap_str(graphic[2].get("@character_name"), sr)[0] or ""

            list_node = _strip_wrappers(p_ivars.get("@list"), sr)
            list_items: list[Any] = (
                list_node[1]
                if (isinstance(list_node, tuple) and list_node and list_node[0] == "ARRAY")
                else []
            )

            page_conds = _extract_page_conditions(
                p_ivars,
                sr,
                sw_names=sw_names,
                var_names=var_names,
                item_names_loader=item_names_loader,
                save_state=save_state,
                map_id=map_id,
                event_id=ev_id,
            )
            branches, dialogues, choices = _extract_command_semantics(
                list_items,
                sr,
                sw_names=sw_names,
                var_names=var_names,
                item_names_loader=item_names_loader,
                save_state=save_state,
                map_id=map_id,
                event_id=ev_id,
            )
            (
                page_transfers,
                page_ces,
                page_sw_sets,
                page_var_sets,
                page_ss_sets,
                _tags,
            ) = _parse_event_commands(
                [raw_page],
                sr,
                map_names,
                transfer_volume_offset=transfer_volume_offset,
                resolved_game_dir=resolved_game_dir,
                resolved_data_dir=resolved_data_dir,
                relay_stub_cache=relay_stub_cache,
            )

            # 收集该页发出的真实连通传送出口（优先中继目标）
            for tr in page_transfers:
                eff_id = tr.effective_target_map_id
                if eff_id is not None and eff_id != map_id and eff_id not in outgoing_by_target:
                    outgoing_by_target[eff_id] = {
                        "target_map_id": eff_id,
                        "target_map_name": tr.effective_target_map_name,
                        "via_event_id": ev_id,
                        "via_event_name": ev_name,
                        "x": ex,
                        "y": ey,
                        "target_x": tr.target_x,
                        "target_y": tr.target_y,
                        "via_relay": tr.relay_target_map_id is not None,
                        "relay_map_id": tr.target_map_id if tr.relay_target_map_id is not None else None,
                        "relay_var_id": tr.relay_var_id,
                    }

            _add_hits("character_name", _match_keywords((character_name,), query_pairs))
            _add_hits("dialogue", _match_keywords(dialogues, query_pairs))
            _add_hits("choice", _match_keywords(choices, query_pairs))
            _add_hits(
                "transfer",
                _match_keywords(
                    (
                        t
                        for tr in page_transfers
                        for t in (tr.target_map_name, tr.relay_target_map_name)
                        if t
                    ),
                    query_pairs,
                ),
            )
            _add_hits(
                "condition",
                _match_keywords(
                    (c["name"] for c in (*page_conds, *branches) if c.get("name")),
                    query_pairs,
                ),
            )

            if (
                page_conds
                or branches
                or dialogues
                or choices
                or page_transfers
                or page_ces
                or page_sw_sets
                or page_var_sets
                or page_ss_sets
            ):
                has_notable_content = True

            dialogue_preview, matched_dialogues = _select_dialogue_preview(dialogues, query_pairs)
            tr_dicts = []
            for tr in page_transfers:
                d = tr.to_dict()
                d["page"] = page_idx
                tr_dicts.append(d)

            page_rec: dict[str, Any] = {
                "page": page_idx,
                "trigger": trigger,
                "trigger_label": EVENT_TRIGGER_LABELS.get(trigger, "") if trigger is not None else "",
                "priority_type": priority_type,
                "through": through,
                "tile_id": tile_id,
                "character_name": character_name,
                "conditions": page_conds,
                "branches": branches,
                "dialogues": dialogue_preview,
                "dialogues_total": len(dialogues),
                "choices": choices,
                "transfers": tr_dicts,
                "common_events": list(page_ces),
                "sets_switches": [dict(item) for item in page_sw_sets],
                "sets_variables": [dict(item) for item in page_var_sets],
                "sets_self_switches": [dict(item) for item in page_ss_sets],
            }
            if matched_dialogues:
                page_rec["matched_dialogues"] = matched_dialogues
            page_records.append(page_rec)

        if query_pairs:
            if not event_hit_keywords:
                continue
        elif not has_notable_content:
            continue

        extracted_events.append(
            {
                "event_id": ev_id,
                "name": ev_name,
                "x": ex,
                "y": ey,
                "pages_count": len(pages_items),
                "matched_keywords": event_hit_keywords,
                "matched_fields": event_hit_fields,
                "pages": page_records,
            }
        )

    extracted_events.sort(key=lambda item: item["event_id"])
    outgoing_list = [outgoing_by_target[mid] for mid in sorted(outgoing_by_target)]

    return {
        "map_id": map_id,
        "map_name": map_name,
        "display_name": display_name,
        "width": width,
        "height": height,
        "area": area,
        "event_count": total_events,
        "skipped": False,
        "skip_reason": None,
        "map_name_matched_keywords": map_name_hits,
        "outgoing_transfers": outgoing_list,
        "events": extracted_events,
    }


# ---------------------------------------------------------------------------
# 显式 CommonEvents.rvdata2 按需只读提取（数组下标 + @id 双兼容）
# ---------------------------------------------------------------------------


def inspect_vxace_common_events(
    game_dir: str | Path,
    ce_ids: Sequence[int],
    *,
    save: str | None = None,
    _preloaded: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """按需单次只读读取 `Data/CommonEvents.rvdata2` 并提取指定公共事件（兼容 `@id` 与数组下标）。"""
    valid_ids = _validate_ce_ids(ce_ids)
    if not valid_ids:
        return []

    if _preloaded is not None:
        resolved_game_dir = _preloaded["resolved_game_dir"]
        resolved_data_dir = _preloaded["resolved_data_dir"]
        map_names = _preloaded["map_names"]
        sw_names = _preloaded["sw_names"]
        var_names = _preloaded["var_names"]
        item_names_loader = _preloaded["item_names_loader"]
        save_state = _preloaded["save_state"]
        relay_stub_cache = _preloaded["relay_stub_cache"]
    else:
        resolved_game_dir, resolved_data_dir = _resolve_game_data_dir(game_dir)
        map_names = _load_map_names(resolved_game_dir, resolved_data_dir)
        sw_names, var_names = _load_system_names(resolved_game_dir, resolved_data_dir)
        item_cache: dict[str, dict[int, str] | None] = {"val": None}

        def item_names_loader() -> dict[int, str]:
            if item_cache["val"] is None:
                item_cache["val"] = _load_item_names(resolved_game_dir, resolved_data_dir)
            return item_cache["val"]

        save_state = _load_save_state(resolved_game_dir, save)
        relay_stub_cache = {}

    ce_path = _resolve_safe_data_file(
        resolved_game_dir,
        resolved_data_dir,
        "CommonEvents.rvdata2",
        must_exist=True,
    )
    assert ce_path is not None
    root, sr = _read_marshal_root(ce_path)
    arr = _strip_wrappers(root, sr)
    if not (isinstance(arr, tuple) and arr and arr[0] == "ARRAY"):
        raise VxAceError("CommonEvents.rvdata2 root is not an Array")

    items = arr[1]
    resolved_entries: dict[int, tuple[Any, int, str]] = {}
    remaining: set[int] = set(valid_ids)

    # Pass 1: 优先直接数组下标精确命中 @id == ce_id
    for cid in list(remaining):
        if 0 <= cid < len(items):
            cand = resolve_link(items[cid], sr)
            if isinstance(cand, tuple) and cand and cand[0] == "OBJ":
                if unwrap_int(cand[2].get("@id"), sr) == cid:
                    resolved_entries[cid] = (cand, cid, "id_and_index")
                    remaining.remove(cid)

    # Pass 2: 若存在未命中，单趟扫描数组按 @id 精确匹配
    if remaining:
        for idx, raw_elem in enumerate(items):
            if not remaining:
                break
            cand = resolve_link(raw_elem, sr)
            if is_nil_node(cand) or not (isinstance(cand, tuple) and cand and cand[0] == "OBJ"):
                continue
            eid = unwrap_int(cand[2].get("@id"), sr)
            if eid in remaining:
                resolved_entries[eid] = (cand, idx, "id")
                remaining.remove(eid)

    # Pass 3: 兼容超 999 大型 Mod（对象 @id == 0 或 None、真实编号位于数组下标）
    for cid in list(remaining):
        if 0 <= cid < len(items):
            cand = resolve_link(items[cid], sr)
            if isinstance(cand, tuple) and cand and cand[0] == "OBJ":
                resolved_entries[cid] = (cand, cid, "index")
                remaining.remove(cid)

    results: list[dict[str, Any]] = []
    for cid in valid_ids:
        found = resolved_entries.get(cid)
        if found is None:
            results.append(
                {
                    "id": cid,
                    "found": False,
                    "array_index": None,
                    "raw_id": None,
                    "matched_by": None,
                    "name": "",
                }
            )
            continue

        ce_obj, array_idx, matched_by = found
        ivars = ce_obj[2]
        raw_id = unwrap_int(ivars.get("@id"), sr)
        name = unwrap_str(ivars.get("@name"), sr)[0] or ""
        trigger = unwrap_int(ivars.get("@trigger"), sr)
        switch_id = unwrap_int(ivars.get("@switch_id"), sr)

        trigger_switch: dict[str, Any] | None = None
        if trigger in (1, 2) and switch_id is not None and switch_id > 0:
            trigger_switch = _build_condition_entry(
                source="common_event",
                kind="switch",
                cond_id=switch_id,
                op="==",
                expected=True,
                sw_names=sw_names,
                var_names=var_names,
                item_names_loader=item_names_loader,
                save_state=save_state,
            )

        list_node = _strip_wrappers(ivars.get("@list"), sr)
        list_items: list[Any] = (
            list_node[1]
            if (isinstance(list_node, tuple) and list_node and list_node[0] == "ARRAY")
            else []
        )
        branches, dialogues, choices = _extract_command_semantics(
            list_items,
            sr,
            sw_names=sw_names,
            var_names=var_names,
            item_names_loader=item_names_loader,
            save_state=save_state,
        )
        # 复用 _parse_event_commands 解析 201 传送（含跨卷中继）/117/121/122
        fake_page = ("OBJ", "RPG::Event::Page", {"@list": ("ARRAY", list_items)})
        (
            transfers,
            nested_ces,
            sw_sets,
            var_sets,
            ss_sets,
            _tags,
        ) = _parse_event_commands(
            [fake_page],
            sr,
            map_names,
            transfer_volume_offset=0,
            resolved_game_dir=resolved_game_dir,
            resolved_data_dir=resolved_data_dir,
            relay_stub_cache=relay_stub_cache,
        )

        results.append(
            {
                "id": cid,
                "found": True,
                "array_index": array_idx,
                "raw_id": raw_id,
                "matched_by": matched_by,
                "name": name,
                "trigger": trigger,
                "trigger_label": _COMMON_EVENT_TRIGGER_LABELS.get(trigger, "") if trigger is not None else "",
                "switch_id": switch_id,
                "trigger_switch": trigger_switch,
                "branches": branches,
                "dialogues": dialogues[:_MAX_DIALOGUE_LINES_PER_PAGE],
                "dialogues_total": len(dialogues),
                "choices": choices,
                "transfers": [tr.to_dict() for tr in transfers],
                "common_events": list(nested_ces),
                "sets_switches": [dict(item) for item in sw_sets],
                "sets_variables": [dict(item) for item in var_sets],
                "sets_self_switches": [dict(item) for item in ss_sets],
            }
        )

    return results


# ---------------------------------------------------------------------------
# 公开主入口：有界多跳只读侦察
# ---------------------------------------------------------------------------


def scout_vxace_maps(
    game_dir: str | Path,
    map_id: int | None = None,
    *,
    start: tuple[int, int] | None = None,
    depth: int = DEFAULT_SCOUT_DEPTH,
    max_fanout: int = DEFAULT_MAX_FANOUT,
    max_maps: int = DEFAULT_MAX_MAPS,
    max_map_area: int = DEFAULT_MAX_MAP_AREA,
    queries: Sequence[str] | str | None = None,
    save: str | None = None,
    common_event_ids: Sequence[int] | None = None,
) -> dict[str, Any]:
    """从指定地图出发执行有界多跳只读事件侦察，可选联动存档进度、起点寻路与指定公共事件提取。"""
    if not _is_int_strict(depth) or not (0 <= depth <= _MAX_SCOUT_DEPTH):
        raise ValueError(f"depth must be an int in 0..{_MAX_SCOUT_DEPTH}, got {depth!r}")
    if not _is_int_strict(max_fanout) or max_fanout < 0:
        raise ValueError(f"max_fanout must be a non-negative int, got {max_fanout!r}")
    if not _is_int_strict(max_maps) or max_maps < 1:
        raise ValueError(f"max_maps must be a positive int, got {max_maps!r}")
    if not _is_int_strict(max_map_area) or max_map_area < 1:
        raise ValueError(f"max_map_area must be a positive int, got {max_map_area!r}")

    valid_map_id = _validate_map_id(map_id) if map_id is not None else None
    valid_start = _validate_coord(start, field="start") if start is not None else None
    valid_queries = _normalize_queries(queries)
    query_pairs = tuple((kw, kw.casefold()) for kw in valid_queries)
    valid_ce_ids = _validate_ce_ids(common_event_ids)

    if valid_map_id is None and not valid_ce_ids:
        raise ValueError("map_id or common_event_ids must be provided")

    resolved_game_dir, resolved_data_dir = _resolve_game_data_dir(game_dir)
    map_names = _load_map_names(resolved_game_dir, resolved_data_dir)
    sw_names, var_names = _load_system_names(resolved_game_dir, resolved_data_dir)
    item_cache: dict[str, dict[int, str] | None] = {"val": None}

    def _item_names_loader() -> dict[int, str]:
        if item_cache["val"] is None:
            item_cache["val"] = _load_item_names(resolved_game_dir, resolved_data_dir)
        return item_cache["val"]

    save_state = _load_save_state(resolved_game_dir, save)
    relay_stub_cache: dict[int, bool] = {}

    visited_maps: list[dict[str, Any]] = []
    skipped_maps: list[dict[str, Any]] = []
    truncated_by_max_maps = False

    if valid_map_id is not None:
        # 若有起点坐标，对起点地图预先加载通行度并建立一次 BFS 树
        start_map_data = None
        start_dist: dict[tuple[int, int], int] = {}
        start_parent: dict[tuple[int, int], tuple[tuple[int, int], int]] = {}
        if valid_start is not None:
            start_map_data = load_vxace_map(resolved_game_dir, valid_map_id)
            start_dist, start_parent = _bfs_reachable_tree(start_map_data, valid_start)

        queue: deque[tuple[int, int, tuple[dict[str, Any], ...]]] = deque([(valid_map_id, 0, ())])
        seen_maps: set[int] = {valid_map_id}

        while queue:
            cur_mid, cur_depth, hop_path = queue.popleft()
            try:
                map_rec = _extract_map_scout_events(
                    resolved_game_dir=resolved_game_dir,
                    resolved_data_dir=resolved_data_dir,
                    map_id=cur_mid,
                    map_names=map_names,
                    sw_names=sw_names,
                    var_names=var_names,
                    item_names_loader=_item_names_loader,
                    save_state=save_state,
                    query_pairs=query_pairs,
                    relay_stub_cache=relay_stub_cache,
                    max_map_area=max_map_area,
                    allow_skip_large=(cur_depth > 0),
                )
            except (FileNotFoundError, VxAceError, OSError) as exc:
                err_rec = {
                    "map_id": cur_mid,
                    "map_name": map_names.get(cur_mid, ""),
                    "display_name": "",
                    "depth": cur_depth,
                    "hop_path": list(hop_path),
                    "skipped": True,
                    "skip_reason": "load_error",
                    "error": str(exc),
                    "outgoing_count": 0,
                    "outgoing_transfers": [],
                    "matched_events_count": 0,
                    "events": [],
                }
                visited_maps.append(err_rec)
                skipped_maps.append(
                    {
                        "map_id": cur_mid,
                        "map_name": map_names.get(cur_mid, ""),
                        "depth": cur_depth,
                        "reason": "load_error",
                        "error": str(exc),
                    }
                )
                continue

            map_rec["depth"] = cur_depth
            map_rec["hop_path"] = list(hop_path)
            outgoing = map_rec["outgoing_transfers"]
            map_rec["outgoing_count"] = len(outgoing)
            map_rec["expand_skipped"] = False

            if map_rec["skipped"]:
                map_rec["expand_skipped"] = True
                map_rec["matched_events_count"] = 0
                visited_maps.append(map_rec)
                skipped_maps.append(
                    {
                        "map_id": cur_mid,
                        "map_name": map_rec["map_name"],
                        "depth": cur_depth,
                        "reason": map_rec["skip_reason"],
                        "width": map_rec["width"],
                        "height": map_rec["height"],
                        "area": map_rec["area"],
                    }
                )
                continue

            # 起点地图联动精确寻路（含墙面门/台座/柜台交互可达性）
            if cur_depth == 0 and start_map_data is not None and valid_start is not None:
                for ev in map_rec["events"]:
                    ev["route"] = _reconstruct_route_from_tree(
                        start_map_data,
                        valid_start,
                        (ev["x"], ev["y"]),
                        start_dist,
                        start_parent,
                        allow_goal_blocked=True,
                    )

            map_rec["matched_events_count"] = len(map_rec["events"])
            visited_maps.append(map_rec)

            # BFS 展开下一跳（高扇出仅记录不展开）
            if cur_depth < depth:
                if len(outgoing) > max_fanout:
                    map_rec["expand_skipped"] = True
                    map_rec["skip_reason"] = "high_fanout"
                    skipped_maps.append(
                        {
                            "map_id": cur_mid,
                            "map_name": map_rec["map_name"],
                            "depth": cur_depth,
                            "reason": "high_fanout",
                            "outgoing_count": len(outgoing),
                            "max_fanout": max_fanout,
                        }
                    )
                else:
                    for edge in outgoing:
                        nxt_id = edge["target_map_id"]
                        if nxt_id in seen_maps:
                            continue
                        if len(seen_maps) >= max_maps:
                            truncated_by_max_maps = True
                            break
                        seen_maps.add(nxt_id)
                        next_hop = (
                            *hop_path,
                            {
                                "from_map_id": cur_mid,
                                "from_map_name": map_rec["map_name"],
                                "event_id": edge["via_event_id"],
                                "x": edge["x"],
                                "y": edge["y"],
                                "to_map_id": nxt_id,
                                "to_map_name": edge["target_map_name"],
                                "target_x": edge["target_x"],
                                "target_y": edge["target_y"],
                                "via_relay": edge["via_relay"],
                                "relay_var_id": edge["relay_var_id"],
                            },
                        )
                        queue.append((nxt_id, cur_depth + 1, next_hop))

    common_events_out: list[dict[str, Any]] = []
    if valid_ce_ids:
        common_events_out = inspect_vxace_common_events(
            resolved_game_dir,
            valid_ce_ids,
            _preloaded={
                "resolved_game_dir": resolved_game_dir,
                "resolved_data_dir": resolved_data_dir,
                "map_names": map_names,
                "sw_names": sw_names,
                "var_names": var_names,
                "item_names_loader": _item_names_loader,
                "save_state": save_state,
                "relay_stub_cache": relay_stub_cache,
            },
        )

    matched_maps = [
        m
        for m in visited_maps
        if m.get("matched_events_count", 0) > 0 or bool(m.get("map_name_matched_keywords"))
    ]
    total_matched_events = sum(m.get("matched_events_count", 0) for m in visited_maps)

    save_summary: dict[str, Any] | None = None
    if save_state is not None:
        save_summary = {
            "save_name": save_state["save_name"],
            "switches_count": len(save_state["switches"]),
            "variables_count": len(save_state["variables"]),
            "self_switches_count": len(save_state["self_switches"]),
        }

    return {
        "engine": "vxace",
        "mode": "scout",
        "game_dir": str(resolved_game_dir),
        "start_map_id": valid_map_id,
        "start_map_name": map_names.get(valid_map_id, "") if valid_map_id is not None else "",
        "start": [valid_start[0], valid_start[1]] if valid_start is not None else None,
        "depth": depth,
        "max_fanout": max_fanout,
        "max_maps": max_maps,
        "max_map_area": max_map_area,
        "queries": list(valid_queries),
        "save": save_summary,
        "visited_maps_count": len(visited_maps),
        "matched_maps_count": len(matched_maps),
        "matched_events_count": total_matched_events,
        "truncated_by_max_maps": truncated_by_max_maps,
        "skipped_maps": skipped_maps,
        "maps": visited_maps,
        "common_events": common_events_out,
    }


__all__ = [
    "DEFAULT_MAX_FANOUT",
    "DEFAULT_MAX_MAPS",
    "DEFAULT_MAX_MAP_AREA",
    "DEFAULT_SCOUT_DEPTH",
    "inspect_vxace_common_events",
    "scout_vxace_maps",
]
