"""Jizai RPG 统一命令行入口（``jizai-rpg``）。

提供：
- ``jizai-rpg ui``：自动挂载 ``rpg_studio`` 后端路由与前端插件目录的自在法 Web 工作台；
- ``jizai-rpg vxace summary|inspect|diff|wash|mute|live|map|scout|doctor``：VX Ace 离线无损分析、地图寻路、高速事件侦察、运行体检、安全写回与只读活体探针入口；
- ``jizai-rpg backup status|config|run|list|diff|restore|watch``：VX Ace / MV / MZ 通用外部存档自动备份、语义快照对比与安全恢复命令行工具。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import sys
import threading
import time
from typing import Any
from urllib.parse import urlencode

from . import __version__
from .marshal48 import MarshalError
from .vxace import VxAceError, VxAceWorkspace

_DEFAULT_MUTE_INDICES = "0,1,2,3,6"
_DIGITS_RE = re.compile(r"^[0-9]+$")


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以标准 JSON 输出结果",
    )


def _parse_indices(raw: str) -> list[int]:
    """解析逗号分隔的非负整数索引列表（保持顺序去重）。"""
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("indices must contain at least one sound index")
    seen: set[int] = set()
    indices: list[int] = []
    for part in parts:
        if not part.isdigit():
            raise ValueError(f"invalid sound index: {part!r}")
        idx = int(part)
        if idx not in seen:
            seen.add(idx)
            indices.append(idx)
    return indices


def _parse_positive_int_list(raw: str, *, flag_name: str) -> list[int]:
    """解析逗号分隔的正整数 ID 列表（支持英文/中文逗号，保序去重）。"""
    if not isinstance(raw, str):
        raise ValueError(f"invalid {flag_name}: expected comma-separated positive integers")
    parts = [seg.strip() for seg in raw.replace("，", ",").split(",") if seg.strip()]
    if not parts:
        raise ValueError(f"{flag_name} must contain at least one positive integer ID")
    seen: set[int] = set()
    ids: list[int] = []
    for part in parts:
        if len(part) > 10 or not _DIGITS_RE.fullmatch(part):
            raise ValueError(f"invalid {flag_name} item: {part!r}")
        val = int(part)
        if val <= 0:
            raise ValueError(f"invalid {flag_name} item: {part!r} (must be positive)")
        if val not in seen:
            seen.add(val)
            ids.append(val)
    return ids


def _parse_xy_coord(raw: str, *, flag_name: str) -> tuple[int, int]:
    """严格解析 ``X,Y`` 格式的两个非负整数坐标。"""
    if not isinstance(raw, str):
        raise ValueError(f"invalid {flag_name}: expected 'X,Y' with two non-negative integers")
    parts = raw.split(",")
    if len(parts) != 2:
        raise ValueError(
            f"invalid {flag_name} {raw!r}: expected 'X,Y' with two non-negative integers"
        )
    coords: list[int] = []
    for seg in parts:
        if not seg or len(seg) > 12 or not _DIGITS_RE.fullmatch(seg):
            raise ValueError(
                f"invalid {flag_name} {raw!r}: expected 'X,Y' with two non-negative integers"
            )
        coords.append(int(seg))
    return (coords[0], coords[1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jizai-rpg",
        description="Jizai RPG — RPG Maker VX Ace / MV / MZ 语义工作台与命令行工具",
    )
    parser.add_argument("--version", action="version", version=f"jizai-rpg {__version__}")
    sub = parser.add_subparsers(dest="command")

    # 1. jizai-rpg ui
    p_ui = sub.add_parser(
        "ui",
        help="启动挂载 RPG Studio 插件的自在法回环 Web 工作台",
    )
    p_ui.add_argument("--home", default=None, help="覆盖 JIZAIHOU_HOME 目录")
    p_ui.add_argument("--host", default="127.0.0.1", help="监听回环地址（默认 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=0, help="监听端口（0 表示自动分配空闲端口）")
    p_ui.add_argument("--token", default=None, help="自定义管理员 Bearer Token")
    p_ui.add_argument("--read-only-token", default=None, help="自定义只读 Bearer Token")
    p_ui.add_argument(
        "--read-only",
        action="store_true",
        help="以只读令牌打开工作台（锁定全部写接口）",
    )
    p_ui.add_argument("--theme", default="mystes-pack", help="默认主题 ID")
    p_ui.add_argument("--preset", default="moss-tactical", help="默认配色预设")
    p_ui.add_argument(
        "--ui-plugin-dir",
        action="append",
        default=[],
        help="额外加载的前端插件目录（可多次指定）",
    )
    p_ui.add_argument("--suite-home", default=None, help="可选四核套件主目录")
    p_ui.add_argument("--no-browser", action="store_true", help="启动后不自动打开系统浏览器")

    # 2. jizai-rpg vxace ...
    p_vx = sub.add_parser("vxace", help="RPG Maker VX Ace (.rvdata2) 离线只读分析与无损写回工具")
    vx_sub = p_vx.add_subparsers(dest="vxace_cmd")

    p_sum = vx_sub.add_parser("summary", help="查看游戏目录摘要、DataEx 缓存与存档列表")
    p_sum.add_argument("game_dir", help="VX Ace 游戏根目录（含 Data/，自动兼容根目录与 Save/ 存档布局）")
    _add_json_flag(p_sum)

    p_insp = vx_sub.add_parser("inspect", help="解析单个 VX Ace 存档的结构化快照")
    p_insp.add_argument("game_dir", help="VX Ace 游戏根目录")
    p_insp.add_argument("save_name", help="存档文件名（如 Save01.rvdata2）")
    _add_json_flag(p_insp)

    p_diff = vx_sub.add_parser("diff", help="对比两个 VX Ace 存档的数值、开关、变量与背包差异")
    p_diff.add_argument("game_dir", help="VX Ace 游戏根目录")
    p_diff.add_argument("save_a", help="基准存档文件名")
    p_diff.add_argument("save_b", help="目标存档文件名")
    _add_json_flag(p_diff)

    p_wash = vx_sub.add_parser(
        "wash",
        help="从 Data/Actors.rvdata2 同步角色中文名与称号（默认干跑，--apply 才落盘）",
    )
    p_wash.add_argument("game_dir", help="VX Ace 游戏根目录")
    p_wash.add_argument("save_name", help="存档文件名（如 Save01.rvdata2）")
    p_wash.add_argument(
        "--apply",
        action="store_true",
        help="实际写盘（先自动留底至存档目录 _versions/，兼容根目录 _versions/ 与 Save/_versions/）",
    )
    _add_json_flag(p_wash)

    p_mute = vx_sub.add_parser(
        "mute",
        help="静音 Data/System.rvdata2 指定索引的系统音效（默认干跑，--apply 才落盘）",
    )
    p_mute.add_argument("game_dir", help="VX Ace 游戏根目录")
    p_mute.add_argument(
        "--indices",
        default=_DEFAULT_MUTE_INDICES,
        help=f"逗号分隔的音效索引列表（默认 {_DEFAULT_MUTE_INDICES}）",
    )
    p_mute.add_argument("--apply", action="store_true", help="实际写盘（先自动留底至 Data/_versions/）")
    p_mute.add_argument(
        "--sync-dataex",
        action="store_true",
        help="若存在超过 16 MiB 的 Data/DataEx.rvdata2 缓存也一并同步补丁",
    )
    p_mute.add_argument(
        "--no-sync-dataex",
        action="store_true",
        help="显式跳过 Data/DataEx.rvdata2 缓存同步",
    )
    _add_json_flag(p_mute)

    p_live = vx_sub.add_parser(
        "live",
        help="只读探测运行中 VX Ace (Game.exe) 进程的实时地图、坐标、金币/步数与可选路线",
    )
    p_live.add_argument(
        "game_dir",
        nargs="?",
        default=None,
        help="VX Ace 游戏根目录（可省略，自动从运行中进程或 MTool 临时联接目录只读定位）",
    )
    p_live.add_argument(
        "--pid",
        type=int,
        default=None,
        help="目标 Game.exe 进程 PID（省略时自动探测唯一进程）",
    )
    p_live.add_argument(
        "--route",
        action="store_true",
        help="联动离线地图通行度计算当前可达传送出口或目标路线",
    )
    p_live.add_argument(
        "--goal",
        default=None,
        help="配合 --route 指定目标坐标 X,Y（两个非负整数）",
    )
    _add_json_flag(p_live)

    p_map = vx_sub.add_parser(
        "map",
        help="离线解析 VX Ace 地图元数据、传送点/事件与 BFS 最短路线",
    )
    p_map.add_argument("game_dir", help="VX Ace 游戏根目录")
    p_map.add_argument("map_id", type=int, help="地图 ID（1..9999）")
    p_map.add_argument(
        "--start",
        default=None,
        help="起点坐标 X,Y（提供时计算可达出口或至 --goal 的最短路线）",
    )
    p_map.add_argument(
        "--goal",
        default=None,
        help="目标坐标 X,Y（必须与 --start 一同使用）",
    )
    _add_json_flag(p_map)

    p_scout = vx_sub.add_parser(
        "scout",
        help="高速只读侦察地图事件全语义、有界多跳连通、存档条件实值与按需公共事件",
    )
    p_scout.add_argument(
        "game_dir",
        nargs="?",
        default=None,
        help="VX Ace 游戏根目录（配合 --live 时可省略，兼容 MTool 临时联接目录只读解析）",
    )
    p_scout.add_argument(
        "--map",
        type=int,
        dest="map_id",
        default=None,
        help="起点地图 ID（1..9999，与 --live 互斥）",
    )
    p_scout.add_argument(
        "--live",
        action="store_true",
        help="从运行中 VX Ace 进程读取实时地图与坐标作为侦察起点",
    )
    p_scout.add_argument(
        "--pid",
        type=int,
        default=None,
        help="配合 --live 指定目标 Game.exe 进程 PID",
    )
    p_scout.add_argument(
        "--start",
        default=None,
        help="当前地图起点坐标 X,Y（对起点地图命中事件附带可达性与分步路线）",
    )
    p_scout.add_argument(
        "--depth",
        type=int,
        default=2,
        help="多跳 BFS 最大深度（默认 2）",
    )
    p_scout.add_argument(
        "--max-fanout",
        type=int,
        default=30,
        help="单图最大展开出口数（默认 30，超限仅记录不展开）",
    )
    p_scout.add_argument(
        "--max-maps",
        type=int,
        default=40,
        help="本次侦察最多访问的地图数量（默认 40）",
    )
    p_scout.add_argument(
        "--query",
        default=None,
        help="逗号分隔的关键词过滤（命中地图名/事件名/对话/选项/NPC图名/传送目标）",
    )
    p_scout.add_argument(
        "--save",
        default=None,
        help="联动存档标注条件当前实值（auto 自动选用最新存档，或指定 SaveXX.rvdata2）",
    )
    p_scout.add_argument(
        "--ce",
        default=None,
        help="逗号分隔的公共事件 ID（仅显式传入时按需读取 Data/CommonEvents.rvdata2）",
    )
    _add_json_flag(p_scout)

    p_doc = vx_sub.add_parser(
        "doctor",
        help="只读四维运行体检：4GB LAA、存档膨胀与高密地图、errors.txt 归因与活进程指标",
    )
    p_doc.add_argument(
        "game_dir",
        nargs="?",
        default=None,
        help="VX Ace 游戏根目录（可省略，未传 --no-live 时自动从运行中进程或 MTool 联接目录只读定位）",
    )
    p_doc.add_argument(
        "--save",
        default=None,
        help="指定要体检的存档文件名（如 Save01.rvdata2，默认自动选用最新存档）",
    )
    p_doc.add_argument(
        "--no-live",
        action="store_true",
        help="跳过活进程内存、GDI/USER 句柄与注入 DLL 检测",
    )
    _add_json_flag(p_doc)

    # 3. jizai-rpg backup ...
    p_bak = sub.add_parser(
        "backup",
        help="RPG Maker (VX Ace / MV / MZ) 外部存档自动守护备份与安全恢复工具",
    )
    bak_sub = p_bak.add_subparsers(dest="backup_cmd")

    def _add_backup_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("game_dir", help="游戏根目录（VX Ace / MV / MZ，自动去引号与子目录回退）")
        sp.add_argument(
            "--home",
            default=None,
            help="覆盖自动备份配置与默认快照目录根（默认 $JIZAIHOU_HOME 或 ~/.jizaihou）",
        )
        sp.add_argument(
            "--backup-root",
            default=None,
            help="显式指定快照存放目录（必须严格位于 game_dir 之外）",
        )
        _add_json_flag(sp)

    def _add_backup_policy_flags(
        sp: argparse.ArgumentParser, *, include_enable_toggle: bool
    ) -> None:
        if include_enable_toggle:
            en_grp = sp.add_mutually_exclusive_group()
            en_grp.add_argument("--enable", action="store_true", help="开启自动备份守护")
            en_grp.add_argument("--disable", action="store_true", help="关闭自动备份守护")
        sp.add_argument(
            "--interval",
            type=float,
            default=None,
            help="轮询扫描间隔（秒，范围 1..300，默认 5.0）",
        )
        sp.add_argument(
            "--max-snapshots",
            type=int,
            default=None,
            help="最多保留快照份数（范围 1..200，默认 20）",
        )
        sp.add_argument(
            "--max-total-mb",
            type=int,
            default=None,
            help="快照总容量上限 MB（范围 8..2048，默认 128）",
        )
        auto_grp = sp.add_mutually_exclusive_group()
        auto_grp.add_argument(
            "--include-autosave",
            dest="include_autosave",
            action="store_true",
            default=None,
            help="包含自动存档（如 AutoSave*.rvdata2 / file0.rmmzsave）",
        )
        auto_grp.add_argument(
            "--no-include-autosave",
            dest="include_autosave",
            action="store_false",
            help="排除自动存档",
        )
        sys_grp = sp.add_mutually_exclusive_group()
        sys_grp.add_argument(
            "--include-system-save",
            dest="include_system_save",
            action="store_true",
            default=None,
            help="包含系统全局存档（如 SystemSave*.rvdata2 / config / global）",
        )
        sys_grp.add_argument(
            "--no-include-system-save",
            dest="include_system_save",
            action="store_false",
            help="排除系统全局存档",
        )

    p_bak_status = bak_sub.add_parser(
        "status",
        help="只读查看目标游戏的自动备份策略、存档探测与快照统计（零写盘）",
    )
    _add_backup_common(p_bak_status)
    p_bak_status.add_argument("--limit", type=int, default=10, help="附带展示的最近快照条数（默认 10）")

    p_bak_cfg = bak_sub.add_parser(
        "config",
        help="配置并持久化目标游戏的自动备份策略（默认关闭，--enable 开启）",
    )
    _add_backup_common(p_bak_cfg)
    _add_backup_policy_flags(p_bak_cfg, include_enable_toggle=True)

    p_bak_run = bak_sub.add_parser(
        "run",
        help="立即执行一次存档扫描与 SHA-256 去重快照（不启动后台线程）",
    )
    _add_backup_common(p_bak_run)
    p_bak_run.add_argument("--reason", default="manual", help="快照触发标签（默认 manual）")
    _add_backup_policy_flags(p_bak_run, include_enable_toggle=False)

    p_bak_list = bak_sub.add_parser(
        "list",
        help="只读列出已留档的外部快照清单（零写盘）",
    )
    _add_backup_common(p_bak_list)
    p_bak_list.add_argument("--limit", type=int, default=30, help="最多返回条数（默认 30）")
    p_bak_list.add_argument("--save", default=None, help="按单个存档文件名筛选（如 Save01.rvdata2）")

    p_bak_diff = bak_sub.add_parser(
        "diff",
        help="只读对比两份自动备份快照，或对比快照与游戏当前存档（VX Ace 语义差 / MV-MZ 元信息差）",
    )
    p_bak_diff.add_argument("game_dir", help="游戏根目录（VX Ace / MV / MZ）")
    p_bak_diff.add_argument("snapshot_id_a", help="基准快照 ID（可从 backup list 获取）")
    p_bak_diff.add_argument(
        "snapshot_id_b",
        nargs="?",
        default=None,
        help="目标快照 ID（省略时自动与游戏目录内同名当前存档对比）",
    )
    p_bak_diff.add_argument(
        "--max-changes",
        type=int,
        default=200,
        help="每类语义变化最大输出条数（1..2000，默认 200）",
    )
    p_bak_diff.add_argument(
        "--home",
        default=None,
        help="覆盖自动备份配置与默认快照目录根（默认 $JIZAIHOU_HOME 或 ~/.jizaihou）",
    )
    p_bak_diff.add_argument(
        "--backup-root",
        default=None,
        help="显式指定快照存放目录（必须严格位于 game_dir 之外）",
    )
    _add_json_flag(p_bak_diff)

    p_bak_restore = bak_sub.add_parser(
        "restore",
        help="安全恢复指定快照至游戏存档目录（默认 --dry-run 预演，--apply 才落盘）",
    )
    p_bak_restore.add_argument("game_dir", help="游戏根目录（VX Ace / MV / MZ）")
    p_bak_restore.add_argument("snapshot_id", help="要恢复的快照 ID（可从 backup list 获取）")
    p_bak_restore.add_argument(
        "--home",
        default=None,
        help="覆盖自动备份配置与默认快照目录根（默认 $JIZAIHOU_HOME 或 ~/.jizaihou）",
    )
    p_bak_restore.add_argument(
        "--backup-root",
        default=None,
        help="显式指定快照存放目录（必须严格位于 game_dir 之外）",
    )
    mode_grp = p_bak_restore.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行完整性预检与目标归属核验，不实际写盘（默认行为）",
    )
    mode_grp.add_argument(
        "--apply",
        action="store_true",
        help="实际恢复写盘（恢复前自动留存 pre_restore 快照并原子替换）",
    )
    _add_json_flag(p_bak_restore)

    p_bak_watch = bak_sub.add_parser(
        "watch",
        help="前台启动轻量级守护轮询监控（需已配置 --enable 或本次附加 --enable，Ctrl+C 优雅停止）",
    )
    _add_backup_common(p_bak_watch)
    _add_backup_policy_flags(p_bak_watch, include_enable_toggle=True)
    p_bak_watch.add_argument(
        "--once",
        action="store_true",
        help="仅执行单轮扫描后退出（不进入持续等待循环）",
    )
    p_bak_watch.add_argument(
        "--duration",
        type=float,
        default=None,
        help="前台守护持续运行秒数上限（用于定时/脚本验证，省略则持续运行直至中断）",
    )

    return parser


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def _format_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "-"
    if size_bytes >= 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MiB ({size_bytes} B)"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KiB ({size_bytes} B)"
    return f"{size_bytes} B"


def _print_vxace_summary(data: dict[str, Any]) -> None:
    print(f"游戏目录: {data['game_dir']}")
    print(f"游戏标题: {data['game_title'] or '(未命名)'}")
    layout_label = "根目录布局" if data.get("save_in_root") else "Save/ 子目录"
    validity = "有效" if data["valid"] else "缺失 Data/ 或存档目录（兼容根目录与 Save/ 布局）"
    print(f"目录校验: {validity} | 存档布局: {layout_label}")
    print(f"数据文件: {len(data['data_files'])} 个 (.rvdata2)")
    if data.get("has_dataex_cache"):
        print(f"DataEx 缓存: 存在 ({_format_size(data.get('dataex_size_bytes'))})")
    else:
        print("DataEx 缓存: 无")
    print(f"存档数量: {data['save_count']}")
    for sv in data["saves"]:
        playtime = sv.get("playtime_s") or "-"
        err = f" [错误: {sv['error']}]" if "error" in sv else ""
        print(f"  - {sv['name']} | {sv['size']} B | 时长 {playtime}{err}")


def _location_label(target: dict[str, Any] | None) -> str:
    if not target:
        return "无"
    return f"#{target['map_id']} {target['map_name']} ({target['x']}, {target['y']})"


def _print_vxace_inspect(data: dict[str, Any]) -> None:
    player = data["player"]
    system = data["system"]
    inv = data["inventory"]
    print(f"存档: {data['save_name']} ({data['file_size']} B, {data['chunks']} chunk)")
    if data.get("header"):
        hdr = data["header"]
        print(f"游玩时长: {hdr.get('playtime_s') or '-'} | 帧数: {hdr.get('frame_count')}")
    print(f"金币: {data['gold']} | 步数: {data['steps']}")
    pending = data.get("pending_transfer")
    print(f"当前地图与坐标: {_location_label(data['current_location'])}")
    if pending:
        print(f"预约传送: {_location_label(pending)}")
    print(
        f"玩家状态: move_speed={player['move_speed']}, through={player['through']} | "
        f"系统标志: encounter_disabled={system['encounter_disabled']}, "
        f"save_disabled={system['save_disabled']}, menu_disabled={system['menu_disabled']}, "
        f"formation_disabled={system['formation_disabled']}"
    )
    print(f"队伍成员 ID: {data['party_actor_ids']} | 角色总数: {len(data['actors'])}")
    print(
        f"背包持有: items={len(inv['items'])} ({inv['formats']['items']}), "
        f"weapons={len(inv['weapons'])} ({inv['formats']['weapons']}), "
        f"armors={len(inv['armors'])} ({inv['formats']['armors']})"
    )
    print(
        f"开关: {data['switches']['on_count']}/{data['switches']['total']} ON ({data['switches']['storage']}) | "
        f"变量: {data['variables']['non_zero_count']}/{data['variables']['total']} 非零 ({data['variables']['storage']})"
    )


def _print_vxace_diff(data: dict[str, Any]) -> None:
    print(f"存档对比: {data['save_a']} -> {data['save_b']}")
    if not data["has_changes"]:
        print("结果: 两份存档无检测到差异。")
        return
    g = data["gold"]
    st = data["steps"]
    mp = data["current_location"]
    print(f"金币: {g['before']} -> {g['after']} (delta={g['delta']:+d})")
    print(f"步数: {st['before']} -> {st['after']} (delta={st['delta']:+d})")
    print(f"当前地图与坐标: {_location_label(mp['before'])} -> {_location_label(mp['after'])}")
    transfer = data["pending_transfer"]
    if transfer["before"] or transfer["after"]:
        print(f"预约传送: {_location_label(transfer['before'])} -> {_location_label(transfer['after'])}")
    if data["player"]:
        print(f"玩家状态变化: {len(data['player'])} 项 {list(data['player'].keys())}")
    if data["system"]:
        print(f"系统标志变化: {len(data['system'])} 项 {list(data['system'].keys())}")
    inv = data["inventory"]
    inv_total = len(inv["items"]) + len(inv["weapons"]) + len(inv["armors"])
    print(
        f"明细变化数: 开关 {len(data['switches'])} 项 | 变量 {len(data['variables'])} 项 | "
        f"背包 {inv_total} 项 | 角色 {len(data['actors'])} 项"
    )


def _print_vxace_wash(data: dict[str, Any]) -> None:
    mode = "已写入" if data["applied"] else ("干跑预演（未写盘）" if data["dry_run"] else "无变动")
    print(f"洗中文名 [{mode}] — {data['save_name']}")
    print(
        f"角色名变更: {data['name_updates']} | 称号变更: {data['nickname_updates']} | "
        f"补丁数: {data['patch_count']} | LINK 冲突跳过: {len(data['conflicts'])}"
    )
    if data.get("backup_path"):
        print(f"备份路径: {data['backup_path']}")
    elif data["dry_run"] and data["changed"]:
        print("提示: 当前为干跑预演，附加 --apply 才会实际备份并写盘。")


def _print_vxace_mute(data: dict[str, Any]) -> None:
    mode = "已写入" if data["applied"] else ("干跑预演（未写盘）" if data["dry_run"] else "无变动")
    if not data["ok"]:
        mode = "部分完成" if data["partial"] else "写入失败"
    print(f"系统音效静音 [{mode}] — Data/System.rvdata2")
    print(f"补丁数: {data['patch_count']} | 变更明细: {len(data['changes'])} 项")
    for ch in data["changes"]:
        print(f"  - #{ch['index']} ({ch['label']}): {ch['field']} {ch['before']!r} -> {ch['after']!r}")
    if data.get("backup_path") and Path(data["backup_path"]).name == "System.rvdata2":
        print(f"System.rvdata2 备份: {data['backup_path']}")
    dx = data.get("dataex_sync") or {}
    if dx.get("detected"):
        action = dx.get("action")
        extra = f" | 备份: {dx['backup_path']}" if dx.get("backup_path") else ""
        hint = f" | 提示: {dx['hint']}" if dx.get("hint") else ""
        print(f"DataEx.rvdata2 同步: {action} ({_format_size(dx.get('size_bytes'))}){extra}{hint}")
    if data["dry_run"] and data["changed"]:
        print("提示: 当前为干跑预演，附加 --apply 才会实际备份并写盘。")


def _format_route_segments(segments: Sequence[dict[str, Any]]) -> str:
    if not segments:
        return "原地(0步)"
    return " -> ".join(f"{seg.get('direction', '?')}{seg.get('steps', 0)}" for seg in segments)


def _format_transfer_target(tr: dict[str, Any]) -> str:
    if tr.get("variable_based"):
        return (
            f"变量传送(map=V#{tr.get('target_map_id_var')}, "
            f"x=V#{tr.get('target_x_var')}, y=V#{tr.get('target_y_var')})"
        )
    if tr.get("relay_target_map_id") is not None:
        r_name = tr.get("relay_target_map_name") or "(未命名)"
        return (
            f"#{tr['relay_target_map_id']} {r_name} ({tr.get('target_x')}, {tr.get('target_y')}) "
            f"[经中继 #{tr.get('target_map_id')}/V#{tr.get('relay_var_id')}]"
        )
    t_name = tr.get("target_map_name") or "(未命名)"
    return f"#{tr.get('target_map_id')} {t_name} ({tr.get('target_x')}, {tr.get('target_y')})"


def _format_interact_suffix(item: dict[str, Any]) -> str:
    pt = item.get("interact_from")
    facing = item.get("facing")
    if isinstance(pt, list) and len(pt) == 2 and facing:
        mode = "隔柜台" if item.get("interact_mode") == "counter" else "相邻"
        return f" | {mode}站({pt[0]},{pt[1]})面朝{facing}交互"
    return ""


def _print_route_summary(route: dict[str, Any]) -> None:
    start = route.get("start") or []
    start_str = f"({start[0]}, {start[1]})" if len(start) == 2 else "-"
    if "goal" in route:
        goal = route.get("goal") or []
        goal_str = f"({goal[0]}, {goal[1]})" if len(goal) == 2 else "-"
        if route.get("reachable"):
            seg_text = _format_route_segments(route.get("segments") or [])
            verts = route.get("vertices") or []
            vert_text = " -> ".join(f"({pt[0]},{pt[1]})" for pt in verts if len(pt) == 2)
            interact_note = _format_interact_suffix(route)
            print(f"目标路线: {start_str} -> {goal_str} | 可达 | {route.get('steps')} 步{interact_note}")
            print(f"  分步: {seg_text}")
            if vert_text:
                print(f"  折线: {vert_text}")
        else:
            print(f"目标路线: {start_str} -> {goal_str} | 不可达")
        return

    transfers = route.get("transfers") or []
    reachable_transfers = [tr for tr in transfers if tr.get("reachable")]
    total_transfers = route.get("transfers_total", len(transfers))
    print(
        f"路线分析: 起点 {start_str} | 可达格数: {route.get('reachable_tile_count', 0)} | "
        f"传送出口: {len(reachable_transfers)}/{total_transfers} 可达"
    )
    for tr in reachable_transfers:
        seg_text = _format_route_segments(tr.get("segments") or [])
        target_desc = _format_transfer_target(tr)
        interact_note = _format_interact_suffix(tr)
        print(
            f"  - E#{tr.get('event_id')} ({tr.get('x')}, {tr.get('y')}) -> {target_desc} | "
            f"{tr.get('steps')} 步{interact_note} | {seg_text}"
        )
    if route.get("transfers_truncated"):
        print(f"  (仅展示前 {len(transfers)} / {total_transfers} 个传送出口)")
    other_sum = route.get("other_events_summary") or {}
    if other_sum.get("total"):
        print(
            f"关键交互点: {other_sum.get('reachable', 0)}/{other_sum.get('total', 0)} 可达 "
            f"(宝箱={other_sum.get('chest', 0)}, 回复={other_sum.get('recovery', 0)}, "
            f"自动={other_sum.get('autorun', 0)}, 接触={other_sum.get('touch', 0)})"
        )


def _print_vxace_live(data: dict[str, Any]) -> None:
    print(
        f"VX Ace 实时探针 | PID: {data.get('pid')} | "
        f"布局校准: {data.get('layout_source') or '-'}"
    )
    mp = data.get("map") or {}
    if mp.get("found"):
        m_name = mp.get("map_name") or "(未命名)"
        dx, dy = mp.get("display_x"), mp.get("display_y")
        disp = f" | 视野=({dx}, {dy})" if (dx is not None and dy is not None) else ""
        print(f"当前地图: #{mp.get('map_id')} {m_name}{disp}")
    else:
        print("当前地图: 未定位")

    pl = data.get("player") or {}
    source = pl.get("source") or "unavailable"
    if pl.get("found"):
        extra_dir = f" | 朝向={pl['direction']}" if pl.get("direction") is not None else ""
        print(f"实时坐标: ({pl.get('x')}, {pl.get('y')}) | 来源: {source}{extra_dir}")
    else:
        print(f"实时坐标: 未定位 | 来源: {source}")

    pt = data.get("party") or {}
    if pt.get("found"):
        battle_str = "是" if pt.get("in_battle") else "否"
        print(f"金币: {pt.get('gold')} | 步数: {pt.get('steps')} | 战斗中: {battle_str}")
    else:
        print("金币/步数: 未定位")

    if data.get("route_error"):
        print(f"路线计算失败: {data['route_error']}")
    elif data.get("route"):
        _print_route_summary(data["route"])


def _print_vxace_map_meta(data: dict[str, Any]) -> None:
    m_name = data.get("map_name") or "(未命名)"
    disp = f" | 显示名: {data['display_name']}" if data.get("display_name") else ""
    print(f"地图 #{data['map_id']} {m_name}{disp}")
    print(
        f"尺寸: {data['width']}x{data['height']} | 卷轴: {data.get('scroll_type_label', data['scroll_type'])} | "
        f"图块集: #{data['tileset_id']} {data.get('tileset_name') or '(未命名)'}"
    )
    print(
        f"事件总数: {data['event_count']} | 阻挡事件格: {data['blocked_coord_count']} | "
        f"传送点: {data['transfers_total']}"
    )
    for tr in data.get("transfers") or []:
        ev_name = tr.get("event_name") or f"EV{tr.get('event_id')}"
        print(
            f"  - [传送] E#{tr.get('event_id')} {ev_name} ({tr.get('x')}, {tr.get('y')}) -> "
            f"{_format_transfer_target(tr)}"
        )
    non_transfer = [ev for ev in (data.get("events") or []) if not ev.get("transfers")]
    for ev in non_transfer[:20]:
        tags = ",".join(ev.get("tags") or [])
        tag_str = f" [{tags}]" if tags else ""
        ev_name = ev.get("name") or f"EV{ev.get('id')}"
        print(f"  - [事件] E#{ev.get('id')} {ev_name} ({ev.get('x')}, {ev.get('y')}){tag_str}")
    if len(non_transfer) > 20:
        print(f"  (其余 {len(non_transfer) - 20} 个非传送事件已省略，可用 --json 查看完整列表)")


def _print_vxace_map_routes(data: dict[str, Any]) -> None:
    m_name = data.get("map_name") or "(未命名)"
    print(
        f"地图 #{data['map_id']} {m_name} ({data['width']}x{data['height']}, "
        f"图块集 #{data['tileset_id']} {data.get('tileset_name') or '(未命名)'})"
    )
    _print_route_summary(data)


def _print_vxace_scout(data: dict[str, Any]) -> None:
    print(f"VX Ace 只读事件侦察 | 游戏目录: {data.get('game_dir')}")
    live_info = data.get("live")
    if isinstance(live_info, dict):
        pl = live_info.get("player") or {}
        pt = live_info.get("party") or {}
        pos_s = f"({pl.get('x')}, {pl.get('y')})" if pl.get("found") else "未定位"
        gold_s = f" | 金币: {pt.get('gold')}" if pt.get("found") else ""
        wrap_s = " [经联接包装解析]" if live_info.get("via_symlink_wrapper") else ""
        print(f"活体来源: PID {live_info.get('pid')} | 实时坐标: {pos_s}{gold_s}{wrap_s}")
    if data.get("start_map_id") is not None:
        st_name = data.get("start_map_name") or "(未命名)"
        st_pt = data.get("start")
        st_pos = f" ({st_pt[0]}, {st_pt[1]})" if isinstance(st_pt, list) and len(st_pt) == 2 else ""
        print(
            f"起点地图: #{data['start_map_id']} {st_name}{st_pos} | "
            f"深度: {data.get('depth')} | 扫描图数: {data.get('visited_maps_count')} | "
            f"命中图数: {data.get('matched_maps_count')} | 命中事件: {data.get('matched_events_count')}"
        )
    if data.get("queries"):
        print(f"关键词过滤: {', '.join(data['queries'])}")
    save_info = data.get("save")
    if isinstance(save_info, dict):
        print(
            f"联动存档: {save_info.get('save_name')} "
            f"(开关 {save_info.get('switches_count')}, 变量 {save_info.get('variables_count')})"
        )
    if data.get("truncated_by_max_maps"):
        print(f"提示: 已达到最大扫描地图上限 max_maps={data.get('max_maps')}，其余分支已截断。")

    skipped = data.get("skipped_maps") or []
    if skipped:
        brief = []
        for sk in skipped:
            name = sk.get("map_name") or "(未命名)"
            reason = sk.get("reason")
            extra = ""
            if reason == "large_map":
                extra = f" {sk.get('width')}x{sk.get('height')}"
            elif reason == "high_fanout":
                extra = f" 出口={sk.get('outgoing_count')}"
            brief.append(f"#{sk.get('map_id')} {name}({reason}{extra})")
        print(f"已跳过展开({len(skipped)}): {', '.join(brief)}")

    queries_active = bool(data.get("queries"))
    for mp in data.get("maps") or []:
        events = mp.get("events") or []
        name_hits = mp.get("map_name_matched_keywords") or []
        if queries_active and not events and not name_hits:
            continue
        if mp.get("skipped"):
            continue
        m_name = mp.get("map_name") or "(未命名)"
        hit_s = f" [图名命中: {','.join(name_hits)}]" if name_hits else ""
        print(
            f"\n[跳数 {mp.get('depth', 0)}] 地图 #{mp.get('map_id')} {m_name} "
            f"({mp.get('width')}x{mp.get('height')}, 出口={mp.get('outgoing_count', 0)}){hit_s}"
        )
        hops = mp.get("hop_path") or []
        if hops:
            trail = " -> ".join(
                f"#{h['from_map_id']} E#{h['event_id']}({h['x']},{h['y']})"
                + (f"[中继V#{h['relay_var_id']}]" if h.get("via_relay") else "")
                + f" => #{h['to_map_id']}({h.get('target_x')},{h.get('target_y')})"
                for h in hops
            )
            print(f"  到达路径: {trail}")

        for ev in events:
            ev_name = ev.get("name") or f"EV{ev.get('event_id')}"
            kw_s = f" [命中: {','.join(ev.get('matched_keywords') or [])}]" if ev.get("matched_keywords") else ""
            route = ev.get("route")
            route_s = ""
            if isinstance(route, dict):
                if route.get("reachable"):
                    seg_text = _format_route_segments(route.get("segments") or [])
                    interact_note = _format_interact_suffix(route)
                    route_s = f" | 可达 {route.get('steps')}步{interact_note} ({seg_text})"
                else:
                    route_s = " | 不可达"
            print(f"  - E#{ev.get('event_id')} {ev_name} ({ev.get('x')}, {ev.get('y')}){kw_s}{route_s}")
            for pg in ev.get("pages") or []:
                trig_s = pg.get("trigger_label") or str(pg.get("trigger"))
                char_s = f" 图元={pg['character_name']}" if pg.get("character_name") else ""
                print(f"      P{pg.get('page')} [{trig_s}, prio={pg.get('priority_type')}{char_s}]")
                if pg.get("conditions"):
                    print("        页条件: " + " ; ".join(c["summary"] for c in pg["conditions"]))
                if pg.get("branches"):
                    b_list = pg["branches"]
                    b_text = " ; ".join(c["summary"] for c in b_list[:10])
                    if len(b_list) > 10:
                        b_text += f" ...(共{len(b_list)}条)"
                    print("        分支条件: " + b_text)
                if pg.get("transfers"):
                    print("        传送: " + " | ".join(_format_transfer_target(t) for t in pg["transfers"]))
                if pg.get("common_events"):
                    print("        公共事件: " + ", ".join(f"CE#{cid}" for cid in pg["common_events"]))
                if pg.get("choices"):
                    print("        选项: " + " / ".join(pg["choices"]))
                dlgs = pg.get("matched_dialogues") or pg.get("dialogues") or []
                if dlgs:
                    shown = dlgs[:6]
                    print("        对话: " + " | ".join(shown))
                    if len(dlgs) > 6 or pg.get("dialogues_total", 0) > len(shown):
                        print(f"        (展示 {len(shown)} / 共 {pg.get('dialogues_total', len(dlgs))} 行对话)")

    ces = data.get("common_events") or []
    if ces:
        print(f"\n公共事件提取 ({len(ces)} 项):")
        for ce in ces:
            if not ce.get("found"):
                print(f"  - CE#{ce.get('id')}: 未找到")
                continue
            trig_s = ce.get("trigger_label") or str(ce.get("trigger"))
            by_s = f", 定位={ce.get('matched_by')}" if ce.get("matched_by") else ""
            print(f"  - CE#{ce.get('id')} {ce.get('name') or '(未命名)'} [{trig_s}{by_s}]")
            if ce.get("trigger_switch"):
                print(f"      触发开关: {ce['trigger_switch']['summary']}")
            if ce.get("branches"):
                print("      分支条件: " + " ; ".join(c["summary"] for c in ce["branches"][:10]))
            if ce.get("transfers"):
                print("      传送: " + " | ".join(_format_transfer_target(t) for t in ce["transfers"]))
            if ce.get("common_events"):
                print("      调用公共事件: " + ", ".join(f"CE#{cid}" for cid in ce["common_events"]))
            if ce.get("choices"):
                print("      选项: " + " / ".join(ce["choices"]))
            if ce.get("dialogues"):
                shown = ce["dialogues"][:6]
                print("      对话: " + " | ".join(shown))


def _print_vxace_doctor(data: dict[str, Any]) -> None:
    level = str(data.get("summary_level") or "ok").lower()
    level_zh = {"critical": "高危 (CRITICAL)", "warn": "警告 (WARN)", "ok": "健康 (OK)"}.get(
        level, level.upper()
    )
    fc = data.get("findings_count") or {}
    wrap_s = " [经联接包装解析]" if data.get("via_symlink_wrapper") else ""
    print(f"VX Ace 运行体检 [{level_zh}] | 游戏目录: {data.get('game_dir')}{wrap_s}")
    print(
        f"告警统计: 高危 {fc.get('critical', 0)} | 警告 {fc.get('warn', 0)} | 提示 {fc.get('info', 0)}"
    )

    findings = data.get("findings") or []
    if findings:
        print("\n诊断告警与建议:")
        for item in findings:
            sev = str(item.get("severity") or "info").upper()
            print(f"  - [{sev}] {item.get('title')}")
            if item.get("detail"):
                print(f"      详情: {item['detail']}")
            if item.get("suggestion"):
                print(f"      建议: {item['suggestion']}")
    else:
        print("\n诊断告警与建议: 未发现已知崩溃或性能风险。")

    laa = data.get("laa") or {}
    if laa.get("found"):
        if laa.get("valid_pe"):
            laa_state = "已开启 (4GB)" if laa.get("laa_enabled") else "未开启 (2GB 上限)"
            print(
                f"\n4GB LAA: {Path(str(laa.get('path') or 'Game.exe')).name} | "
                f"{laa.get('pe_format')}/{laa.get('machine_name')} | "
                f"Characteristics={laa.get('characteristics_hex')} | {laa_state}"
            )
        else:
            print(f"\n4GB LAA: PE 解析异常 ({laa.get('error') or laa.get('error_code')})")
    else:
        print("\n4GB LAA: 未找到主程序 .exe")

    sm = data.get("save_map") or {}
    if sm.get("has_save"):
        print(
            f"存档与地图: {sm.get('save_name')} ({sm.get('save_size_mb')} MiB) | "
            f"对象 {sm.get('total_objects')} / AST 节点 {sm.get('total_ast_nodes')}"
        )
        ce_info = sm.get("common_events") or {}
        if ce_info.get("skipped_reason") == "large_file_fast_skip":
            ce_mb = (ce_info.get("size_bytes") or 0) / (1024 * 1024)
            ce_txt = f"快速跳过({ce_mb:.1f} MiB)"
        else:
            ce_txt = str(sm.get("active_parallel_common_events"))
        print(
            f"  当前地图 #{sm.get('map_id')} | 活跃事件 {sm.get('active_events')} | "
            f"并行事件 {sm.get('parallel_events')} | 行走图种类 {sm.get('unique_character_names')} | "
            f"激活并行公共事件 {ce_txt} | "
            f"缩放模式={'开启' if sm.get('zoom_mode') else '关闭'}"
        )
        top_keys = sm.get("top_bloat_keys") or []
        if top_keys:
            brief = ", ".join(
                f"{k.get('key')}({float(k.get('byte_ratio', 0)) * 100:.1f}%)"
                for k in top_keys[:4]
            )
            print(f"  体积占比前键: {brief}")
    else:
        print("存档与地图: 未检测到可分析存档")

    elog = data.get("errors_log") or {}
    if elog.get("exists"):
        latest = elog.get("latest") or {}
        if latest:
            loc = f" @ {latest['script_location']}" if latest.get("script_location") else ""
            print(
                f"errors.txt: 共 {elog.get('total_entries', len(elog.get('entries') or []))} 条 | "
                f"最新: {latest.get('exception_class') or '未知异常'}{loc}"
            )
            if latest.get("diagnosis_zh"):
                print(f"  归因: {latest['diagnosis_zh']}")
        else:
            print(f"errors.txt: 存在（未解析到有效异常条）")
    else:
        print("errors.txt: 无报错日志")

    live = data.get("live") or {}
    if live.get("skipped"):
        print("活进程诊断: 已跳过 (--no-live)")
    elif live.get("running"):
        ratio = live.get("memory_pressure_ratio")
        ratio_s = f" ({ratio * 100:.1f}%/{live.get('va_limit_gb', 2)}GB)" if isinstance(ratio, (int, float)) else ""
        print(
            f"活进程诊断: PID {live.get('pid')} ({live.get('name')}) | "
            f"虚拟内存 {live.get('virtual_mb')} MiB / 私有内存 {live.get('private_mb')} MiB{ratio_s} | "
            f"GDI={live.get('gdi_handles')} USER={live.get('user_handles')} | "
            f"非系统DLL={len(live.get('non_system_dlls') or [])}"
        )
    else:
        print("活进程诊断: 未检测到匹配运行中进程")


def _is_unc_or_device_path(text: str) -> bool:
    """拦截 Windows UNC 网络路径与设备命名空间前缀，杜绝 SMB 445 外连与 NTLM 泄漏。"""
    if len(text) >= 2 and text[0] in ("\\", "/") and text[1] in ("\\", "/"):
        return True
    norm = text.replace("/", "\\").lower()
    return (
        norm.startswith("\\\\")
        or norm.startswith("\\\\?\\unc\\")
        or norm.startswith("\\\\.\\")
    )


def _has_cli_game_root_marker(target_dir: Path) -> bool:
    """判断目录是否包含 VX Ace / MZ / MV 或 ``.rgss3a`` 游戏根目录标志。"""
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
        for entry in target_dir.iterdir():
            if not entry.is_symlink() and entry.name.lower().endswith(".rgss3a") and entry.is_file():
                return True
    except OSError:
        return False
    return False


def _normalize_cli_game_dir(raw_dir: str) -> Path:
    """剥除首尾空白及成对引号，严格拦截 UNC/设备路径，并兼容文件与 Data/Save/www 子目录回退到根目录。"""
    if not isinstance(raw_dir, str) or "\x00" in raw_dir or any(ord(ch) < 32 for ch in raw_dir):
        raise ValueError("invalid game_dir")
    text = raw_dir.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        raise ValueError("game_dir must not be empty")
    if _is_unc_or_device_path(text):
        raise ValueError("UNC or device paths are not allowed for game_dir")
    try:
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise ValueError("UNC or device paths are not allowed for game_dir")
        candidate = expanded.resolve()
        is_file = candidate.is_file()
        is_dir = candidate.is_dir() if not is_file else False
    except ValueError:
        raise
    except OSError as exc:
        raise ValueError(f"invalid game_dir: {exc}") from None
    if is_file:
        parent = candidate.parent
        parent_low = parent.name.lower()
        if parent_low in ("data", "save", "www"):
            grand = parent.parent
            if parent_low in ("data", "save") and grand.name.lower() == "www":
                great_grand = grand.parent
                if great_grand != grand and _has_cli_game_root_marker(great_grand):
                    return great_grand
            if grand != parent and _has_cli_game_root_marker(grand):
                return grand
        return parent
    if is_dir:
        name_low = candidate.name.lower()
        if name_low in ("data", "save", "www"):
            parent = candidate.parent
            if name_low in ("data", "save") and parent.name.lower() == "www":
                grand = parent.parent
                if grand != parent and _has_cli_game_root_marker(grand):
                    return grand
            if parent != candidate and _has_cli_game_root_marker(parent):
                return parent
    return candidate


def _run_ui(args: argparse.Namespace, *, engine: Any | None = None) -> int:
    try:
        from jizaihou.bridges.web_ui import JizaiWebWorkbench
        from jizaihou.engine import JizaiEngine

        from .workbench_plugin import UI_PLUGIN_DIR, attach_to_engine
    except ModuleNotFoundError as exc:
        missing_name = exc.name or ""
        if (
            missing_name == "jizaihou"
            or missing_name.startswith("jizaihou.")
            or (not missing_name and "jizaihou" in str(exc))
        ):
            print(
                "错误: 启动 Web 工作台（jizai-rpg ui）需要先安装可选底座 jizaihou。\n"
                "安装方式示例：\n"
                '  pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"\n'
                '  # 或使用 uv：uv pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"\n'
                "  # 本地源码开发可运行：pip install -e ../jizaihou\n"
                "提示: 离线查看与修改 VX Ace 存档无需 jizaihou，可直接运行 `jizai-rpg vxace --help`。",
                file=sys.stderr,
                flush=True,
            )
            return 1
        raise

    plugin_dirs: list[str] = [str(UI_PLUGIN_DIR)]
    for raw_dir in args.ui_plugin_dir:
        if raw_dir and raw_dir not in plugin_dirs:
            plugin_dirs.append(raw_dir)

    ro_token = args.read_only_token
    if args.read_only and not ro_token:
        ro_token = secrets.token_hex(32)

    engine_ctx = nullcontext(engine) if engine is not None else JizaiEngine(home=args.home)
    stop_event = threading.Event()

    prev_sigterm: Any = None
    has_sigterm = hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread()

    def _on_sigterm(_signum: int, _frame: Any) -> None:
        stop_event.set()

    with engine_ctx as active_engine:
        attach_to_engine(active_engine)
        with JizaiWebWorkbench(
            active_engine,
            host=args.host,
            port=args.port,
            token=args.token,
            plugin_dirs=plugin_dirs,
            suite_home=args.suite_home,
            read_only_token=ro_token,
        ) as workbench:
            display_token = workbench.read_only_token if args.read_only else workbench.token
            url = (
                workbench.url
                + "#"
                + urlencode(
                    {
                        "token": display_token,
                        "theme": args.theme,
                        "preset": args.preset,
                        "panel": "rpg_studio",
                    }
                )
            )
            print(url, file=sys.stdout, flush=True)
            if not args.no_browser:
                import webbrowser

                webbrowser.open(url)
            if has_sigterm:
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, _on_sigterm)
            try:
                while not stop_event.is_set() and not workbench._stopped.is_set():
                    stop_event.wait(0.2)
            except KeyboardInterrupt:
                pass
            finally:
                if has_sigterm and prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                workbench.stop()
    return 0


def _resolve_readonly_cli_game_dir(raw_dir: str) -> tuple[Path, bool]:
    """仅用于只读命令（`vxace live`/`vxace scout`）：支持引号剥除、UNC拦截与 MTool 联接包装安全解析。"""
    if not isinstance(raw_dir, str) or "\x00" in raw_dir or any(ord(ch) < 32 for ch in raw_dir):
        raise ValueError("invalid game_dir")
    text = raw_dir.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        raise ValueError("game_dir must not be empty")
    if _is_unc_or_device_path(text):
        raise ValueError("UNC or device paths are not allowed for game_dir")

    from . import vxace_live

    expanded = Path(text).expanduser()
    if _is_unc_or_device_path(str(expanded)):
        raise ValueError("UNC or device paths are not allowed for game_dir")

    ro_info = vxace_live.resolve_readonly_game_dir(expanded)
    if ro_info is not None:
        return Path(ro_info["resolved_game_dir"]), bool(ro_info["via_symlink_wrapper"])

    return _normalize_cli_game_dir(raw_dir), False


def _resolve_live_pid_and_dir(
    raw_game_dir: str | None,
    raw_pid: int | None,
    *,
    require_game_dir: bool,
) -> tuple[int, Path | None, bool]:
    """解析 `vxace live` / `vxace scout --live` 的目标 PID 与只读真实游戏目录（自动识别 MTool 联接）。"""
    from . import vxace_live

    game_dir: Path | None = None
    via_wrapper = False
    if raw_game_dir is not None:
        game_dir, via_wrapper = _resolve_readonly_cli_game_dir(raw_game_dir)
        if not game_dir.is_dir():
            raise FileNotFoundError(f"Game directory not found: {game_dir}")

    if raw_pid is not None:
        if not (0 < raw_pid <= 0xFFFFFFFF):
            raise ValueError(
                f"invalid --pid: {raw_pid} (must be a positive 32-bit integer)"
            )
        pid = raw_pid
        if game_dir is None:
            proc_dir = vxace_live.resolve_process_game_dir(pid)
            if proc_dir is not None:
                game_dir = Path(proc_dir["resolved_game_dir"])
                via_wrapper = bool(proc_dir["via_symlink_wrapper"])
    else:
        procs = vxace_live.find_vxace_processes()
        if not procs:
            raise vxace_live.VxAceLiveError(
                "未检测到运行中的 VX Ace (Game.exe) 进程，请先启动游戏或通过 --pid 指定目标 PID。"
            )
        if len(procs) > 1:
            pid_list = ", ".join(
                f"{proc.get('pid')} ({proc.get('name') or 'Game.exe'})"
                for proc in procs
            )
            raise vxace_live.VxAceLiveError(
                f"检测到多个候选 VX Ace 进程: {pid_list}；请通过 --pid 显式指定目标 PID。"
            )
        proc0 = procs[0]
        pid = int(proc0["pid"])
        if game_dir is None:
            cand_dir = proc0.get("resolved_game_dir") or proc0.get("game_dir")
            if cand_dir:
                game_dir = Path(cand_dir)
                via_wrapper = bool(proc0.get("via_symlink_wrapper"))

    if require_game_dir and game_dir is None:
        raise vxace_live.VxAceLiveError(
            "无法从运行中进程自动识别 VX Ace 游戏根目录，请显式传入 game_dir 路径。"
        )
    return pid, game_dir, via_wrapper


def _resolve_doctor_cli_game_dir(raw_game_dir: str | None, *, include_live: bool) -> Path:
    """解析 `vxace doctor` 的只读游戏目录（去引号、UNC 拦截、兼容 MTool 联接，未传时可从活进程定位）。"""
    if raw_game_dir is not None:
        text = _strip_cli_path_quotes(raw_game_dir, field="game_dir")
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise ValueError("UNC or device paths are not allowed for game_dir")
        if not os.path.lexists(expanded):
            raise FileNotFoundError(f"Game directory not found: {expanded}")

        from . import vxace_live

        ro_info = vxace_live.resolve_readonly_game_dir(expanded)
        if ro_info is not None:
            return expanded
        if _is_cli_link_or_junction(expanded):
            return expanded
        return _normalize_cli_game_dir(raw_game_dir)

    if not include_live:
        raise ValueError("game_dir is required when --no-live is specified")

    from . import vxace_live

    procs = vxace_live.find_vxace_processes()
    if not procs:
        raise vxace_live.VxAceLiveError(
            "未检测到运行中的 VX Ace (Game.exe) 进程，请显式传入 game_dir 路径。"
        )
    if len(procs) > 1:
        pid_list = ", ".join(
            f"{proc.get('pid')} ({proc.get('name') or 'Game.exe'})" for proc in procs
        )
        raise vxace_live.VxAceLiveError(
            f"检测到多个候选 VX Ace 进程: {pid_list}；请显式传入 game_dir 路径。"
        )
    proc0 = procs[0]
    cand_dir = proc0.get("game_dir") or proc0.get("resolved_game_dir")
    if not cand_dir:
        raise vxace_live.VxAceLiveError(
            "无法从运行中进程自动识别 VX Ace 游戏根目录，请显式传入 game_dir 路径。"
        )
    return Path(str(cand_dir))


def _run_vxace(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if not args.vxace_cmd:
        parser.parse_args(["vxace", "--help"])
        return 0

    as_json = bool(getattr(args, "as_json", False))
    try:
        if args.vxace_cmd == "doctor":
            from . import vxace_doctor

            include_live = not bool(args.no_live)
            target_dir = _resolve_doctor_cli_game_dir(args.game_dir, include_live=include_live)
            result = vxace_doctor.run_vxace_doctor(
                target_dir,
                save_name=args.save,
                include_live=include_live,
            )
            if as_json:
                _print_json(result)
            else:
                _print_vxace_doctor(result)
            return 0

        if args.vxace_cmd == "live":
            from . import vxace_live

            goal_tuple = (
                _parse_xy_coord(args.goal, flag_name="--goal")
                if args.goal is not None
                else None
            )
            pid, game_dir, via_wrapper = _resolve_live_pid_and_dir(
                args.game_dir,
                args.pid,
                require_game_dir=bool(args.route),
            )
            with vxace_live.VxAceLiveProbe(pid, game_dir=game_dir) as probe:
                result = probe.get_overview(
                    include_route=bool(args.route),
                    goal=goal_tuple,
                )
            if via_wrapper:
                result["via_symlink_wrapper"] = True
            if as_json:
                _print_json(result)
            else:
                _print_vxace_live(result)
            return 0

        if args.vxace_cmd == "scout":
            from . import vxace_scout

            ce_ids = (
                _parse_positive_int_list(args.ce, flag_name="--ce")
                if args.ce is not None
                else None
            )
            start_pt = (
                _parse_xy_coord(args.start, flag_name="--start")
                if args.start is not None
                else None
            )
            live_meta: dict[str, Any] | None = None
            target_map_id = args.map_id

            if args.live:
                from . import vxace_live

                if target_map_id is not None:
                    raise ValueError("--map and --live cannot be combined")
                pid, game_dir, via_wrapper = _resolve_live_pid_and_dir(
                    args.game_dir,
                    args.pid,
                    require_game_dir=True,
                )
                assert game_dir is not None
                with vxace_live.VxAceLiveProbe(pid, game_dir=game_dir) as probe:
                    overview = probe.get_overview(include_route=False)
                mp_info = overview.get("map") or {}
                pl_info = overview.get("player") or {}
                if not mp_info.get("found") or not isinstance(mp_info.get("map_id"), int):
                    raise vxace_live.VxAceLiveError(
                        "未能从运行中 VX Ace 进程读取当前地图 ID，请确认游戏已进入地图场景后重试。"
                    )
                target_map_id = int(mp_info["map_id"])
                if start_pt is None and pl_info.get("found"):
                    px, py = pl_info.get("x"), pl_info.get("y")
                    if type(px) is int and type(py) is int:
                        start_pt = (px, py)
                live_meta = {
                    "pid": pid,
                    "via_symlink_wrapper": via_wrapper,
                    "map": mp_info,
                    "player": pl_info,
                    "party": overview.get("party"),
                }
            else:
                if args.pid is not None:
                    raise ValueError("--pid requires --live")
                if args.game_dir is None:
                    raise ValueError("game_dir is required unless --live is specified")
                game_dir, _ = _resolve_readonly_cli_game_dir(args.game_dir)
                if not game_dir.is_dir():
                    raise FileNotFoundError(f"Game directory not found: {game_dir}")
                if target_map_id is None and not ce_ids:
                    raise ValueError("one of --map, --live, or --ce is required")
                if start_pt is not None and target_map_id is None:
                    raise ValueError("--start requires --map or --live")

            result = vxace_scout.scout_vxace_maps(
                game_dir,
                target_map_id,
                start=start_pt,
                depth=args.depth,
                max_fanout=args.max_fanout,
                max_maps=args.max_maps,
                queries=args.query,
                save=args.save,
                common_event_ids=ce_ids,
            )
            if live_meta is not None:
                result["live"] = live_meta
            if as_json:
                _print_json(result)
            else:
                _print_vxace_scout(result)
            return 0

        game_dir = _normalize_cli_game_dir(args.game_dir)

        if args.vxace_cmd == "map":
            from . import vxace_map

            if args.start is None:
                if args.goal is not None:
                    raise ValueError("--goal requires --start X,Y")
                map_data = vxace_map.load_vxace_map(game_dir, args.map_id)
                transfers: list[dict[str, Any]] = []
                for ev in map_data.events:
                    trigger_label = (
                        vxace_map.EVENT_TRIGGER_LABELS.get(ev.trigger, "")
                        if ev.trigger is not None
                        else ""
                    )
                    for tr in ev.transfers:
                        transfers.append(
                            {
                                "event_id": ev.id,
                                "event_name": ev.name,
                                "x": ev.x,
                                "y": ev.y,
                                "trigger": ev.trigger,
                                "trigger_label": trigger_label,
                                **tr.to_dict(),
                            }
                        )
                result = {
                    "map_id": map_data.map_id,
                    "map_name": map_data.map_name,
                    "display_name": map_data.display_name,
                    "width": map_data.width,
                    "height": map_data.height,
                    "scroll_type": map_data.scroll_type,
                    "scroll_type_label": vxace_map.SCROLL_TYPE_LABELS.get(
                        map_data.scroll_type, str(map_data.scroll_type)
                    ),
                    "tileset_id": map_data.tileset_id,
                    "tileset_name": map_data.tileset_name,
                    "event_count": len(map_data.events),
                    "blocked_coord_count": len(map_data.blocked_coords),
                    "transfers_total": len(transfers),
                    "transfers": transfers,
                    "events": [ev.to_dict() for ev in map_data.events],
                }
                if as_json:
                    _print_json(result)
                else:
                    _print_vxace_map_meta(result)
                return 0

            start_pt = _parse_xy_coord(args.start, flag_name="--start")
            goal_pt = (
                _parse_xy_coord(args.goal, flag_name="--goal")
                if args.goal is not None
                else None
            )
            result = vxace_map.analyze_map_routes(
                game_dir,
                args.map_id,
                start_pt,
                goal=goal_pt,
            )
            if as_json:
                _print_json(result)
            else:
                _print_vxace_map_routes(result)
            return 0

        ws = VxAceWorkspace(game_dir)
        if args.vxace_cmd == "summary":
            result = ws.summary()
            if as_json:
                _print_json(result)
            else:
                _print_vxace_summary(result)
            return 0

        if args.vxace_cmd == "inspect":
            result = ws.inspect_save(args.save_name)
            if as_json:
                _print_json(result)
            else:
                _print_vxace_inspect(result)
            return 0

        if args.vxace_cmd == "diff":
            result = ws.diff_saves(args.save_a, args.save_b)
            if as_json:
                _print_json(result)
            else:
                _print_vxace_diff(result)
            return 0

        if args.vxace_cmd == "wash":
            result = ws.wash_actor_names(args.save_name, dry_run=not args.apply)
            if as_json:
                _print_json(result)
            else:
                _print_vxace_wash(result)
            return 0

        if args.vxace_cmd == "mute":
            if args.sync_dataex and args.no_sync_dataex:
                raise ValueError("--sync-dataex and --no-sync-dataex cannot be combined")
            indices = _parse_indices(args.indices)
            updates = [{"index": idx, "mute": True} for idx in indices]
            sync_dataex = not args.no_sync_dataex
            sync_dataex_large = bool(args.sync_dataex)
            result = ws.mutate_system_sounds(
                updates,
                dry_run=not args.apply,
                sync_dataex=sync_dataex,
                sync_dataex_large=sync_dataex_large,
            )
            if as_json:
                _print_json(result)
            else:
                _print_vxace_mute(result)
            return 0 if result["ok"] else 1

        parser.error(f"unknown vxace subcommand: {args.vxace_cmd}")
        return 2
    except (FileNotFoundError, ValueError, MarshalError, VxAceError) as exc:
        code = getattr(exc, "code", None)
        if as_json:
            payload: dict[str, Any] = {"ok": False, "error": str(exc)}
            if code:
                payload["code"] = code
            _print_json(payload)
        else:
            print(f"错误: {exc}", file=sys.stderr, flush=True)
        return 1


# ---------------------------------------------------------------------------
# jizai-rpg backup 子命令实现（严格懒导入 save_backup）
# ---------------------------------------------------------------------------


def _strip_cli_path_quotes(raw_path: str, *, field: str) -> str:
    if not isinstance(raw_path, str) or "\x00" in raw_path or any(ord(ch) < 32 for ch in raw_path):
        raise ValueError(f"invalid {field}")
    text = raw_path.strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    if _is_unc_or_device_path(text):
        raise ValueError(f"UNC or device paths are not allowed for {field}")
    return text


def _is_cli_link_or_junction(path: Path) -> bool:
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


def _normalize_cli_backup_game_dir(raw_dir: str) -> Path:
    """清洗自动备份 `game_dir`（绝不静默解开 symlink/junction，同时兼容文件与子目录回退）。"""
    text = _strip_cli_path_quotes(raw_dir, field="game_dir")
    expanded = Path(text).expanduser()
    if _is_unc_or_device_path(str(expanded)):
        raise ValueError("UNC or device paths are not allowed for game_dir")
    if not os.path.lexists(expanded):
        raise FileNotFoundError(f"Game directory not found: {expanded}")
    if _is_cli_link_or_junction(expanded):
        # 交给 save_backup 统一抛出 symlink_not_allowed，避免静默穿越软链
        return expanded
    candidate = expanded.resolve(strict=True)
    if candidate.is_file():
        parent = candidate.parent
        parent_low = parent.name.lower()
        if parent_low in ("data", "save", "www"):
            grand = parent.parent
            if parent_low in ("data", "save") and grand.name.lower() == "www":
                great_grand = grand.parent
                if great_grand != grand and _has_cli_game_root_marker(great_grand):
                    return great_grand
            if grand != parent and _has_cli_game_root_marker(grand):
                return grand
        return parent
    if candidate.is_dir():
        name_low = candidate.name.lower()
        if name_low in ("data", "save", "www"):
            parent = candidate.parent
            if name_low in ("data", "save") and parent.name.lower() == "www":
                grand = parent.parent
                if grand != parent and _has_cli_game_root_marker(grand):
                    return grand
            if parent != candidate and _has_cli_game_root_marker(parent):
                return parent
    return candidate


def _resolve_cli_backup_home(raw_home: str | None) -> Path:
    if raw_home is not None:
        text = _strip_cli_path_quotes(raw_home, field="--home")
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise ValueError("UNC or device paths are not allowed for --home")
        return expanded.resolve(strict=False)
    env_home = os.environ.get("JIZAIHOU_HOME")
    if env_home and env_home.strip():
        text = _strip_cli_path_quotes(env_home, field="JIZAIHOU_HOME")
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise ValueError("UNC or device paths are not allowed for JIZAIHOU_HOME")
        return expanded.resolve(strict=False)
    return (Path.home() / ".jizaihou").resolve(strict=False)


def _cli_norm_dir_key(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _load_cli_backup_config(config_path: Path) -> dict[str, dict[str, Any]]:
    if not os.path.lexists(config_path):
        return {}
    if _is_cli_link_or_junction(config_path):
        raise ValueError(f"Auto-backup config file must not be a symlink: {config_path}")
    info = config_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Auto-backup config path is not a regular file: {config_path}")
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"Failed to parse auto-backup config {config_path}: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("games"), dict):
        raise ValueError(f"Invalid auto-backup config schema: {config_path}")
    result: dict[str, dict[str, Any]] = {}
    for _, entry in data["games"].items():
        if not isinstance(entry, dict) or not isinstance(entry.get("game_dir"), str):
            continue
        result[_cli_norm_dir_key(entry["game_dir"])] = dict(entry)
    return result


def _save_cli_backup_config(config_path: Path, entries: dict[str, dict[str, Any]]) -> None:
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
        {"schema_version": 1, "games": games_payload},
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


def _resolve_cli_backup_root(
    game_dir: Path,
    home_dir: Path,
    raw_backup_root: str | None,
    saved_entry: dict[str, Any] | None,
) -> Path:
    if raw_backup_root is not None:
        text = _strip_cli_path_quotes(raw_backup_root, field="--backup-root")
        expanded = Path(text).expanduser()
        if _is_unc_or_device_path(str(expanded)):
            raise ValueError("UNC or device paths are not allowed for --backup-root")
        return expanded
    if saved_entry and isinstance(saved_entry.get("backup_root"), str) and saved_entry["backup_root"].strip():
        saved_root = _strip_cli_path_quotes(saved_entry["backup_root"], field="backup_root")
        return Path(saved_root).expanduser()
    game_hash = hashlib.sha256(_cli_norm_dir_key(game_dir).encode("utf-8")).hexdigest()[:16]
    return (home_dir / "rpg_auto_backups" / game_hash).resolve(strict=False)


def _collect_cli_policy_patch(args: argparse.Namespace) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if getattr(args, "enable", False):
        patch["enabled"] = True
    elif getattr(args, "disable", False):
        patch["enabled"] = False
    if getattr(args, "interval", None) is not None:
        patch["interval_sec"] = args.interval
    if getattr(args, "max_snapshots", None) is not None:
        patch["max_snapshots"] = args.max_snapshots
    if getattr(args, "max_total_mb", None) is not None:
        patch["max_total_mb"] = args.max_total_mb
    if getattr(args, "include_autosave", None) is not None:
        patch["include_autosave"] = bool(args.include_autosave)
    if getattr(args, "include_system_save", None) is not None:
        patch["include_system_save"] = bool(args.include_system_save)
    return patch


def _print_backup_status(data: dict[str, Any]) -> None:
    pol = data.get("policy") or {}
    state_label = "已开启" if data.get("enabled") else "已关闭（默认）"
    print(f"游戏目录: {data.get('game_dir')}")
    print(f"引擎类型: {data.get('engine') or 'unknown'} | 存档目录: {data.get('save_dir') or '-'}")
    print(f"外部快照目录: {data.get('backup_root')}")
    print(
        f"自动备份状态: {state_label} | 间隔: {pol.get('interval_sec')}s | "
        f"最多保留: {pol.get('max_snapshots')} 份 / {pol.get('max_total_mb')} MB"
    )
    print(
        f"监控选项: include_autosave={pol.get('include_autosave')} | "
        f"include_system_save={pol.get('include_system_save')}"
    )
    print(
        f"当前存档: {data.get('save_count', 0)} 个 | 已留档快照: {data.get('snapshot_count', 0)} 份 "
        f"({_format_size(data.get('total_bytes', 0))})"
    )
    latest = data.get("latest_snapshot")
    if isinstance(latest, dict):
        print(
            f"最新快照: {latest.get('snapshot_id')} | {latest.get('save_name')} | "
            f"{latest.get('created_at')} | {latest.get('reason')}"
        )


def _print_backup_snapshots(game_dir: str, snapshots: list[dict[str, Any]]) -> None:
    print(f"自动备份快照清单 ({len(snapshots)} 份) — {game_dir}")
    if not snapshots:
        print("  (暂无快照记录)")
        return
    for item in snapshots:
        sha_short = str(item.get("sha256") or "")[:10]
        print(
            f"  - {item.get('snapshot_id')} | {item.get('save_name')} | "
            f"{item.get('reason')} | {_format_size(item.get('size'))} | sha256={sha_short}"
        )


def _print_backup_run(data: dict[str, Any]) -> None:
    print(
        f"立即快照完成 — 引擎: {data.get('engine')} | 新增: {data.get('created_count', 0)} 份 | "
        f"未变化跳过: {data.get('skipped_unchanged', 0)} 份"
    )
    for snap in data.get("created") or []:
        print(
            f"  + {snap.get('snapshot_id')} | {snap.get('save_name')} | "
            f"{_format_size(snap.get('size'))}"
        )
    pruned = data.get("pruned")
    if isinstance(pruned, dict) and pruned.get("pruned_count"):
        print(
            f"配额裁剪: 已清理 {pruned['pruned_count']} 份旧快照 "
            f"(释放 {_format_size(pruned.get('freed_bytes', 0))})"
        )


def _print_backup_restore(data: dict[str, Any]) -> None:
    mode = "已恢复" if data.get("restored") else "干跑预演（未写盘）"
    print(f"自动备份恢复 [{mode}] — {data.get('snapshot_id')}")
    print(
        f"目标存档: {data.get('target_rel_path')} ({_format_size(data.get('size'))}) | "
        f"sha256={str(data.get('sha256') or '')[:12]}"
    )
    if data.get("pre_restore_snapshot_id"):
        print(f"恢复前留底快照: {data['pre_restore_snapshot_id']}")
    elif data.get("dry_run"):
        print("提示: 当前为干跑预演，附加 --apply 才会实际留底并恢复写盘。")


def _print_backup_diff(data: dict[str, Any]) -> None:
    mode = data.get("mode")
    target_b_label = (
        f"快照 {data.get('snapshot_id_b')}"
        if mode == "snapshot_vs_snapshot"
        else f"当前存档 ({data.get('save_name')})"
    )
    print(
        f"快照对比 [{data.get('engine')}] — {data.get('snapshot_id_a')} -> {target_b_label}"
    )
    sha_info = data.get("sha256") or {}
    size_delta = data.get("size_delta")
    size_delta_s = f"{size_delta:+d} B" if isinstance(size_delta, int) else "-"
    mtime_delta = data.get("mtime_delta_sec")
    mtime_s = f"{mtime_delta:+.1f}s" if isinstance(mtime_delta, (int, float)) else "-"
    print(
        f"字节一致: {'是' if data.get('same_bytes') else '否'} | 体积差: {size_delta_s} | "
        f"时间差: {mtime_s} | SHA256: {str(sha_info.get('a') or '')[:10]} -> {str(sha_info.get('b') or '-')[:10]}"
    )
    if data.get("current_save_missing"):
        print("提示: 游戏目录内当前同名存档不存在。")
    if data.get("semantic_error"):
        print(f"语义解析降级: {data['semantic_error']}")

    if not data.get("semantic_available"):
        if data.get("engine") in ("mv", "mz"):
            print("说明: MV/MZ 存档当前仅输出字节、SHA-256 与修改时间等元信息对比。")
        return

    if not data.get("has_semantic_changes"):
        print("语义结果: 两份 VX Ace 存档在进度、金币、开关、变量与背包上无差异。")
        return

    hdr = data.get("header") or {}
    ha, hb = hdr.get("a") or {}, hdr.get("b") or {}
    print(
        f"游玩时长: {ha.get('playtime_s') or '-'} -> {hb.get('playtime_s') or '-'} | "
        f"领队等级: {ha.get('lead_level')} -> {hb.get('lead_level')}"
    )
    loc = data.get("location") or {}
    print(
        f"当前位置: {_location_label(loc.get('a'))} -> {_location_label(loc.get('b'))}"
    )
    gold = data.get("gold") or {}
    gd = gold.get("delta")
    gd_s = f" ({gd:+d})" if isinstance(gd, int) else ""
    print(f"金币: {gold.get('a')} -> {gold.get('b')}{gd_s}")

    sw_list = data.get("switches_changed") or []
    var_list = data.get("variables_changed") or []
    item_list = data.get("items_changed") or []
    print(
        f"明细变化: 开关 {data.get('switches_changed_total', len(sw_list))} 项 | "
        f"变量 {data.get('variables_changed_total', len(var_list))} 项 | "
        f"物品/装备 {data.get('items_changed_total', len(item_list))} 项"
    )
    for sw in sw_list[:12]:
        nm = f" {sw['name']}" if sw.get("name") else ""
        print(f"  [SW#{sw['id']}{nm}] {sw['before']} -> {sw['after']}")
    for vr in var_list[:12]:
        nm = f" {vr['name']}" if vr.get("name") else ""
        d = f" ({vr['delta']:+d})" if isinstance(vr.get("delta"), int) else ""
        print(f"  [VAR#{vr['id']}{nm}] {vr['before']} -> {vr['after']}{d}")
    for it in item_list[:12]:
        nm = f" {it['name']}" if it.get("name") else ""
        print(f"  [{it['kind']}#{it['id']}{nm}] {it['before']} -> {it['after']} ({it['delta']:+d})")
    if data.get("switches_truncated") or data.get("variables_truncated") or data.get("items_truncated"):
        print("提示: 部分变化列表已按 --max-changes 截断。")


def _run_backup(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if not args.backup_cmd:
        parser.parse_args(["backup", "--help"])
        return 0

    as_json = bool(getattr(args, "as_json", False))
    # 严格按需懒导入 save_backup，确保顶层导入 cli 不触发 save_backup 加载
    from . import save_backup

    try:
        game_dir = _normalize_cli_backup_game_dir(args.game_dir)
        home_dir = _resolve_cli_backup_home(args.home)
        config_path = home_dir / "rpg_auto_backup.json"
        entries = _load_cli_backup_config(config_path)
        key = _cli_norm_dir_key(game_dir)
        saved_entry = entries.get(key)
        base_policy = (
            save_backup.SaveBackupPolicy.from_dict(saved_entry.get("policy"))
            if saved_entry is not None
            else save_backup.SaveBackupPolicy()
        )
        backup_root = _resolve_cli_backup_root(
            game_dir, home_dir, args.backup_root, saved_entry
        )

        if args.backup_cmd == "status":
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=base_policy)
            st = store.status()
            snaps = store.list_snapshots(limit=args.limit)
            result = {
                "ok": True,
                **st,
                "configured": saved_entry is not None,
                "config_path": str(config_path),
                "snapshots": snaps,
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_status(result)
            return 0

        if args.backup_cmd == "list":
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=base_policy)
            snaps = store.list_snapshots(limit=args.limit, save_name=args.save)
            result = {
                "ok": True,
                "game_dir": str(store.game_dir),
                "backup_root": str(store.backup_root),
                "count": len(snaps),
                "snapshots": snaps,
                "items": snaps,
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_snapshots(str(store.game_dir), snaps)
            return 0

        if args.backup_cmd == "diff":
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=base_policy)
            diff = store.diff_snapshots(
                args.snapshot_id_a,
                args.snapshot_id_b,
                max_changes=args.max_changes,
            )
            result = {
                "game_dir": str(store.game_dir),
                "backup_root": str(store.backup_root),
                **diff,
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_diff(result)
            return 0

        if args.backup_cmd == "config":
            patch = _collect_cli_policy_patch(args)
            detected = save_backup.detect_save_targets(game_dir)
            if not detected.get("supported"):
                raise save_backup.SaveBackupError(
                    f"Unsupported or unrecognized RPG Maker game directory: {game_dir}",
                    code="unsupported_game_dir",
                )
            new_policy = save_backup.SaveBackupPolicy.from_dict(patch, base=base_policy)
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=new_policy)
            entries[_cli_norm_dir_key(store.game_dir)] = {
                "game_dir": str(store.game_dir),
                "backup_root": str(store.backup_root),
                "policy": new_policy.to_dict(),
                "updated_at": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            _save_cli_backup_config(config_path, entries)
            st = store.status()
            result = {
                "ok": True,
                **st,
                "configured": True,
                "persisted": True,
                "config_path": str(config_path),
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_status(result)
                print(f"配置已保存至: {config_path}")
            return 0

        if args.backup_cmd == "run":
            patch = _collect_cli_policy_patch(args)
            effective_policy = (
                save_backup.SaveBackupPolicy.from_dict(patch, base=base_policy)
                if patch
                else base_policy
            )
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=effective_policy)
            receipt = store.scan_once(force=True, reason=args.reason)
            result = {
                "ok": True,
                "game_dir": str(store.game_dir),
                "backup_root": str(store.backup_root),
                **receipt,
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_run(result)
            return 0

        if args.backup_cmd == "restore":
            dry_run = not bool(args.apply)
            store = save_backup.SaveAutoBackupStore(game_dir, backup_root, policy=base_policy)
            receipt = store.restore_snapshot(args.snapshot_id, dry_run=dry_run)
            result = {
                "game_dir": str(store.game_dir),
                "backup_root": str(store.backup_root),
                **receipt,
            }
            if as_json:
                _print_json(result)
            else:
                _print_backup_restore(result)
            return 0

        if args.backup_cmd == "watch":
            patch = _collect_cli_policy_patch(args)
            if args.disable:
                raise save_backup.SaveBackupError(
                    "自动备份守护已通过 --disable 关闭，不启动监控线程。",
                    code="watch_disabled",
                )
            if args.duration is not None and (args.duration <= 0 or args.duration > 86_400):
                raise ValueError("--duration must be within (0, 86400]")
            effective_policy = (
                save_backup.SaveBackupPolicy.from_dict(patch, base=base_policy)
                if patch
                else base_policy
            )
            if args.once:
                store = save_backup.SaveAutoBackupStore(
                    game_dir, backup_root, policy=effective_policy
                )
                receipt = store.scan_once(force=True, reason="watch")
                result = {
                    "ok": True,
                    "mode": "once",
                    "game_dir": str(store.game_dir),
                    "backup_root": str(store.backup_root),
                    **receipt,
                }
                if as_json:
                    _print_json(result)
                else:
                    _print_backup_run(result)
                return 0

            if not effective_policy.enabled:
                raise save_backup.SaveBackupError(
                    "该游戏自动备份默认关闭；请附加 --enable 启动前台守护，或先执行 `jizai-rpg backup config <dir> --enable`。",
                    code="auto_backup_disabled",
                )

            stop_event = threading.Event()
            prev_sigterm: Any = None
            has_sigterm = (
                hasattr(signal, "SIGTERM")
                and threading.current_thread() is threading.main_thread()
            )

            def _on_watch_sigterm(_signum: int, _frame: Any) -> None:
                stop_event.set()

            with save_backup.SaveBackupWatcher() as watcher:
                init_status = watcher.configure_game(game_dir, backup_root, effective_policy)
                if not as_json:
                    print(
                        f"已启动自动备份守护 | 游戏: {init_status['game_dir']} | "
                        f"间隔: {effective_policy.interval_sec}s | 备份目录: {init_status['backup_root']}",
                        flush=True,
                    )
                if has_sigterm:
                    prev_sigterm = signal.getsignal(signal.SIGTERM)
                    signal.signal(signal.SIGTERM, _on_watch_sigterm)
                deadline = (
                    time.monotonic() + float(args.duration)
                    if args.duration is not None
                    else None
                )
                try:
                    while not stop_event.is_set():
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            stop_event.wait(min(0.2, remaining))
                        else:
                            stop_event.wait(0.2)
                except KeyboardInterrupt:
                    pass
                finally:
                    if has_sigterm and prev_sigterm is not None:
                        signal.signal(signal.SIGTERM, prev_sigterm)
                final_status = watcher.get_status(init_status["game_dir"])

            final_status["watcher_running"] = False
            result = {"ok": True, "mode": "watch", **final_status}
            if as_json:
                _print_json(result)
            else:
                print(
                    f"守护已停止 | 扫描轮次: {final_status.get('scan_runs', 0)} | "
                    f"累计快照: {final_status.get('snapshot_count', 0)} 份",
                    flush=True,
                )
            return 0

        parser.error(f"unknown backup subcommand: {args.backup_cmd}")
        return 2
    except (FileNotFoundError, ValueError, MarshalError, VxAceError, save_backup.SaveBackupError) as exc:
        code = getattr(exc, "code", None)
        if as_json:
            payload: dict[str, Any] = {"ok": False, "error": str(exc)}
            if code:
                payload["code"] = code
            _print_json(payload)
        else:
            print(f"错误: {exc}", file=sys.stderr, flush=True)
        return 1


def main(
    argv: Sequence[str] | None = None,
    *,
    engine: Any | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "ui":
        return _run_ui(args, engine=engine)

    if args.command == "vxace":
        return _run_vxace(args, parser)

    if args.command == "backup":
        return _run_backup(args, parser)

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
