"""Jizai RPG 统一命令行入口（``jizai-rpg``）。

提供：
- ``jizai-rpg ui``：自动挂载 ``rpg_studio`` 后端路由与前端插件目录的自在法 Web 工作台；
- ``jizai-rpg vxace summary|inspect|diff|wash|mute``：VX Ace 离线无损分析与安全写回快捷入口。
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from contextlib import nullcontext
import json
from pathlib import Path
import secrets
import signal
import sys
import threading
from typing import Any
from urllib.parse import urlencode

from . import __version__
from .marshal48 import MarshalError
from .vxace import VxAceError, VxAceWorkspace

_DEFAULT_MUTE_INDICES = "0,1,2,3,6"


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


def _run_vxace(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if not args.vxace_cmd:
        parser.parse_args(["vxace", "--help"])
        return 0

    as_json = bool(getattr(args, "as_json", False))
    try:
        ws = VxAceWorkspace(_normalize_cli_game_dir(args.game_dir))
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
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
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

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
