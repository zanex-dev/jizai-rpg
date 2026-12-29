"""Jizai RPG CLI 端到端测试与顶层包导出校验。

覆盖：
- `jizai_rpg` 顶层统一导出与懒加载（含 `vxace_map`/`vxace_live` 零 `jizaihou` 强制依赖校验）；
- `jizai-rpg vxace summary|inspect|diff|wash|mute|map|live`（默认文本输出与 `--json`，dry_run 与 `--apply`，`--sync-dataex`）；
- `jizai-rpg ui` 真实回环拉起（正常模式与 `--read-only` 模式），校验 `/api/rpg/status`、
  `/ext/rpg_studio/rpg.js` 与 `POST /api/rpg/vxace/open`（200）及优雅退出零 `ResourceWarning`。
"""

from __future__ import annotations

from contextlib import closing, redirect_stderr, redirect_stdout
import http.client
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import jizai_rpg
from jizai_rpg import cli as rpg_cli
from jizai_rpg.marshal48 import RubyObject, RubyRawStr, RubySymbol, RubyUserDef, dump_marshal
try:
    from test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )
except ImportError:
    from tests.test_marshal48_and_vxace import (
        _build_standard_save_bytes,
        _build_synthetic_database,
    )

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_url_and_token(raw_line: str) -> tuple[str, int, str]:
    parsed = urlsplit(raw_line.strip())
    assert parsed.scheme == "http", raw_line
    assert parsed.hostname in ("127.0.0.1", "localhost", "::1"), raw_line
    assert parsed.port is not None, raw_line
    frag = parse_qs(parsed.fragment)
    token = frag.get("token", [""])[0]
    assert token, f"Missing token in fragment: {raw_line}"
    assert frag.get("panel") == ["rpg_studio"], f"Missing panel=rpg_studio in fragment: {raw_line}"
    return parsed.hostname, parsed.port, token


def _http_call(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    raw_body: bytes | None = None
    if body is not None:
        raw_body = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    with closing(http.client.HTTPConnection(host, port, timeout=5)) as conn:
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()


class TestTopLevelExports(unittest.TestCase):
    def test_unified_exports_accessible(self) -> None:
        expected = {
            "PLUGIN_NAME",
            "UI_PLUGIN_DIR",
            "VXACE_SOUND_LABELS",
            "MarshalError",
            "MarshalReader",
            "MarshalWriter",
            "MvMzCdpAdapter",
            "MvMzError",
            "SaveAutoBackupStore",
            "SaveBackupError",
            "SaveBackupPolicy",
            "SaveBackupWatcher",
            "VxAceDoctorError",
            "VxAceError",
            "VxAceLiveError",
            "VxAceLiveProbe",
            "VxAceMapData",
            "VxAceWorkspace",
            "__version__",
            "analyze_map_routes",
            "apply_byte_patches",
            "attach_to_engine",
            "build_mvmz_jct_bundle",
            "detect_save_targets",
            "diagnose_live_process",
            "diagnose_save_and_map",
            "dump_marshal",
            "dump_marshal_chunks",
            "encode_marshal_long",
            "find_shortest_path",
            "find_vxace_processes",
            "inspect_pe_laa",
            "inspect_vxace_common_events",
            "load_vxace_map",
            "parse_all_chunks",
            "parse_errors_log",
            "register_rpg_plugin",
            "resolve_readonly_game_dir",
            "run_vxace_doctor",
            "scout_vxace_maps",
            "unwrap_str",
        }
        self.assertTrue(expected.issubset(set(jizai_rpg.__all__)))
        for name in expected:
            self.assertTrue(hasattr(jizai_rpg, name), f"Missing export: {name}")
            self.assertIsNotNone(getattr(jizai_rpg, name))
        self.assertEqual(jizai_rpg.PLUGIN_NAME, "rpg_studio")
        self.assertTrue(jizai_rpg.UI_PLUGIN_DIR.is_dir())

    def test_lazy_exports_defer_submodules_and_require_no_jizaihou(self) -> None:
        script = r"""
import sys
sys.modules["jizaihou"] = None
sys.modules["jizaihou.backends"] = None
sys.modules["jizaihou.backends.win32_memory"] = None
sys.modules["jizaihou.state"] = None
sys.modules["jizaihou.state.native_slot"] = None

import jizai_rpg

for mod in (
    "jizai_rpg.vxace_map",
    "jizai_rpg.vxace_live",
    "jizai_rpg.vxace_scout",
    "jizai_rpg.vxace_doctor",
    "jizai_rpg.save_backup",
    "jizai_rpg.mvmz",
    "jizai_rpg.workbench_plugin",
):
    assert mod not in sys.modules, f"{mod} eagerly imported on top-level import"

import jizai_rpg.cli
assert "jizai_rpg.save_backup" not in sys.modules, "jizai_rpg.save_backup eagerly imported by cli"
assert "jizai_rpg.vxace_doctor" not in sys.modules, "jizai_rpg.vxace_doctor eagerly imported by cli"

for sym in (
    "VxAceMapData",
    "load_vxace_map",
    "find_shortest_path",
    "analyze_map_routes",
    "scout_vxace_maps",
    "inspect_vxace_common_events",
):
    assert getattr(jizai_rpg, sym) is not None, sym
assert "jizai_rpg.vxace_live" not in sys.modules
assert "jizai_rpg.vxace_doctor" not in sys.modules

for sym in (
    "VxAceDoctorError",
    "inspect_pe_laa",
    "parse_errors_log",
    "diagnose_save_and_map",
    "diagnose_live_process",
    "run_vxace_doctor",
    "VxAceLiveError",
    "VxAceLiveProbe",
    "find_vxace_processes",
    "resolve_readonly_game_dir",
):
    assert getattr(jizai_rpg, sym) is not None, sym
assert "jizai_rpg.workbench_plugin" not in sys.modules
print("OK_LAZY_NO_JIZAIHOU")
"""
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        self.assertIn("OK_LAZY_NO_JIZAIHOU", proc.stdout)
        self.assertNotIn("ResourceWarning", proc.stderr)


def _build_synthetic_map_files(data_dir: Path) -> None:
    """在 `data_dir` 中生成离线 `Tilesets.rvdata2` 与 `Map001.rvdata2`（含墙体、传送与宝箱事件）。"""
    flags = [0] * 16
    flags[1] = 0x00  # 全向可通行地面
    flags[2] = 0x0F  # 四向阻挡墙体
    flags_table = RubyUserDef(
        "Table",
        struct.pack("<5I", 1, len(flags), 1, 1, len(flags))
        + struct.pack(f"<{len(flags)}H", *flags),
    )
    tileset1 = RubyObject("RPG::Tileset", {"@id": 1, "@name": "测试图块集", "@flags": flags_table})
    (data_dir / "Tilesets.rvdata2").write_bytes(dump_marshal([None, tileset1]))

    width, height, zsize = 6, 5, 3
    total = width * height * zsize
    grid = [0] * total
    for y in range(height):
        for x in range(width):
            grid[x + y * width] = 1
    # 在 (2, 1) 放置墙体，迫使 (1, 1) -> (4, 1) 绕行
    grid[2 + 1 * width] = 2
    map_table = RubyUserDef(
        "Table",
        struct.pack("<5I", 3, width, height, zsize, total)
        + struct.pack(f"<{total}h", *grid),
    )

    def _cmd(code: int, params: list[object]) -> RubyObject:
        return RubyObject("RPG::EventCommand", {"@code": code, "@indent": 0, "@parameters": params})

    def _page(
        *,
        trigger: int,
        priority_type: int,
        through: bool,
        commands: list[RubyObject],
        character_name: str = "",
    ) -> RubyObject:
        return RubyObject(
            "RPG::Event::Page",
            {
                "@condition": RubyObject("RPG::Event::Page::Condition", {}),
                "@graphic": RubyObject(
                    "RPG::Event::Page::Graphic",
                    {
                        "@tile_id": 0,
                        "@character_name": character_name,
                        "@character_index": 0,
                        "@direction": 2,
                        "@pattern": 1,
                    },
                ),
                "@move_type": 0,
                "@move_speed": 3,
                "@move_frequency": 3,
                "@walk_anime": True,
                "@step_anime": False,
                "@direction_fix": False,
                "@through": through,
                "@priority_type": priority_type,
                "@trigger": trigger,
                "@list": [*commands, _cmd(0, [])],
            },
        )

    ev_transfer = RubyObject(
        "RPG::Event",
        {
            "@id": 1,
            "@name": "前往迷宫",
            "@x": 4,
            "@y": 1,
            "@pages": [
                _page(
                    trigger=1,
                    priority_type=0,
                    through=False,
                    commands=[_cmd(201, [0, 12, 3, 5, 2])],
                )
            ],
        },
    )
    ev_chest = RubyObject(
        "RPG::Event",
        {
            "@id": 2,
            "@name": "补给宝箱",
            "@x": 1,
            "@y": 3,
            "@pages": [
                _page(
                    trigger=0,
                    priority_type=1,
                    through=False,
                    character_name="!Chest",
                    commands=[_cmd(125, [0, 0, 500]), _cmd(123, ["A", 0])],
                )
            ],
        },
    )
    map_obj = RubyObject(
        "RPG::Map",
        {
            "@display_name": "新手村广场",
            "@tileset_id": 1,
            "@width": width,
            "@height": height,
            "@scroll_type": 0,
            "@data": map_table,
            "@events": {1: ev_transfer, 2: ev_chest},
        },
    )
    (data_dir / "Map001.rvdata2").write_bytes(dump_marshal(map_obj))


class TestCliVxAceCommands(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.game_dir = self.root / "SampleVxAce"
        self.data_dir = self.game_dir / "Data"
        self.save_dir = self.game_dir / "Save"
        self.save_dir.mkdir(parents=True, exist_ok=True)
        _build_synthetic_database(self.data_dir)
        (self.save_dir / "Save01.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=1200, map_id=1, x=10, y=15)
        )
        (self.save_dir / "Save02.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=6500, map_id=12, x=4, y=9)
        )

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = rpg_cli.main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_pending_transfer_locations(self):
        from jizai_rpg.vxace import VxAceWorkspace
        VxAceWorkspace(self.game_dir).mutate_save("Save01.rvdata2", {"teleport": {"map_id": 12, "x": 7, "y": 8}})
        for args in (["inspect", str(self.game_dir), "Save01.rvdata2"],
                     ["diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2"]):
            code, out, err = self._run_cli(["vxace", *args])
            self.assertEqual(code, 0, err)
            self.assertRegex(out, r"预约传送.*#12.*\(7, 8\)")
            self.assertRegex(out, r"当前地图.*#1 .*\(10, 15\)")

    def test_summary_inspect_and_diff_both_modes(self) -> None:
        # summary (默认文本 + --json)
        code, out, err = self._run_cli(["vxace", "summary", str(self.game_dir)])
        self.assertEqual(code, 0, err)
        self.assertIn("洁净室幻想录", out)
        self.assertIn("Save01.rvdata2", out)

        code, out, err = self._run_cli(["vxace", "summary", str(self.game_dir), "--json"])
        self.assertEqual(code, 0, err)
        summary = json.loads(out)
        self.assertTrue(summary["valid"])
        self.assertEqual(summary["save_count"], 2)
        self.assertFalse(summary["has_dataex_cache"])

        # inspect (默认文本 + --json)
        code, out, err = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2"])
        self.assertEqual(code, 0, err)
        self.assertIn("金币: 1200", out)
        self.assertIn("伊利亚斯维尔", out)

        code, out, err = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0, err)
        snap = json.loads(out)
        self.assertEqual(snap["gold"], 1200)
        self.assertEqual(snap["map_id"], 1)

        # diff (默认文本 + --json)
        code, out, err = self._run_cli(
            ["vxace", "diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("Save01.rvdata2 -> Save02.rvdata2", out)
        self.assertIn("+5300", out)

        code, out, err = self._run_cli(
            ["vxace", "diff", str(self.game_dir), "Save01.rvdata2", "Save02.rvdata2", "--json"]
        )
        self.assertEqual(code, 0, err)
        diff = json.loads(out)
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["gold"]["delta"], 5300)

    def test_wash_dry_run_default_and_apply(self) -> None:
        save_path = self.save_dir / "Save01.rvdata2"
        orig_bytes = save_path.read_bytes()

        # 默认 dry_run 不改盘
        code, out, err = self._run_cli(["vxace", "wash", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0, err)
        dry = json.loads(out)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertGreater(dry["name_updates"], 0)
        self.assertEqual(save_path.read_bytes(), orig_bytes)
        self.assertFalse((self.save_dir / "_versions").exists())

        # 默认文本输出也包含干跑提示
        code, text_out, err = self._run_cli(["vxace", "wash", str(self.game_dir), "Save01.rvdata2"])
        self.assertEqual(code, 0, err)
        self.assertIn("干跑预演", text_out)
        self.assertIn("--apply", text_out)

        # --apply 实际落盘并创建备份
        code, out, err = self._run_cli(
            ["vxace", "wash", str(self.game_dir), "Save01.rvdata2", "--apply", "--json"]
        )
        self.assertEqual(code, 0, err)
        applied = json.loads(out)
        self.assertFalse(applied["dry_run"])
        self.assertTrue(applied["applied"])
        self.assertTrue(Path(applied["backup_path"]).is_file())

        # 回读验证中文名已生效
        code, out, _ = self._run_cli(["vxace", "inspect", str(self.game_dir), "Save01.rvdata2", "--json"])
        self.assertEqual(code, 0)
        actors = {a["actor_id"]: a["name"] for a in json.loads(out)["actors"]}
        self.assertEqual(actors[1], "路卡")
        self.assertEqual(actors[2], "爱丽丝")

    def test_mute_dry_run_apply_and_dataex_sync_flags(self) -> None:
        sys_path = self.data_dir / "System.rvdata2"
        orig_sys = sys_path.read_bytes()

        # 准备超大 DataEx.rvdata2 测试跳过保护与 --sync-dataex
        dx_sys = RubyObject(
            "RPG::System",
            {
                "@game_title": "洁净室幻想录",
                "@switches": [None],
                "@variables": [None],
                "@sounds": [
                    RubyObject("RPG::SE", {"@name": f"SE_{i}", "@volume": 80, "@pitch": 100})
                    for i in range(7)
                ],
            },
        )
        large_dx = dump_marshal(
            {
                RubySymbol("system"): dx_sys,
                RubySymbol("pad"): RubyRawStr(b"A" * (16 * 1024 * 1024 + 512)),
            }
        )
        dx_path = self.data_dir / "DataEx.rvdata2"
        dx_path.write_bytes(large_dx)

        # 默认 dry_run 不改盘且大缓存报告 skipped_large_cache
        code, out, err = self._run_cli(["vxace", "mute", str(self.game_dir), "--json"])
        self.assertEqual(code, 0, err)
        dry = json.loads(out)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertEqual(dry["dataex_sync"]["action"], "skipped_large_cache")
        self.assertEqual(sys_path.read_bytes(), orig_sys)

        # 默认文本输出验证
        code, txt_out, err = self._run_cli(["vxace", "mute", str(self.game_dir), "--indices", "0,1"])
        self.assertEqual(code, 0, err)
        self.assertIn("skipped_large_cache", txt_out)

        # --apply --sync-dataex 同步补丁超大缓存
        code, out, err = self._run_cli(
            [
                "vxace",
                "mute",
                str(self.game_dir),
                "--indices",
                "0,1,2,3,6",
                "--apply",
                "--sync-dataex",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        applied = json.loads(out)
        self.assertTrue(applied["applied"])
        self.assertEqual(applied["dataex_sync"]["action"], "patched")
        self.assertTrue(applied["dataex_sync"]["applied"])
        self.assertTrue(Path(applied["dataex_sync"]["backup_path"]).is_file())

    def test_error_handling_returns_nonzero(self) -> None:
        code, out, err = self._run_cli(
            ["vxace", "inspect", str(self.game_dir), "../Data/System.rvdata2", "--json"]
        )
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertTrue(payload["error"])

        code, out, err = self._run_cli(
            ["vxace", "mute", str(self.game_dir), "--indices", "bad"]
        )
        self.assertEqual(code, 1)
        self.assertIn("错误:", err)

    def test_vxace_strips_quotes_and_falls_back_from_files(self) -> None:
        (self.game_dir / "Game.exe").write_bytes(b"VX_EXE")
        for raw_dir in (
            f'"{self.game_dir}"',
            f"'{self.game_dir}'",
            f'  "{self.game_dir}"  ',
            f'"{self.game_dir / "Game.exe"}"',
            f'"{self.game_dir / "Save" / "Save01.rvdata2"}"',
            f'"{self.game_dir / "Data" / "System.rvdata2"}"',
        ):
            code, out, err = self._run_cli(["vxace", "summary", raw_dir, "--json"])
            self.assertEqual(code, 0, (raw_dir, err))
            summary = json.loads(out)
            self.assertTrue(summary["valid"], raw_dir)
            self.assertEqual(summary["game_dir"], str(self.game_dir.resolve()), raw_dir)
            self.assertEqual(summary["save_count"], 2, raw_dir)

        code, out, err = self._run_cli(["vxace", "summary", '""', "--json"])
        self.assertEqual(code, 1)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertIn("empty", payload["error"].lower())

    def test_vxace_directory_self_fallback_unc_blocking_and_root_save_layout_text(self) -> None:
        # 1. 直接传入 Data/ 或 Save/ 子目录本身时自动回退至游戏根目录
        for raw_dir in (
            str(self.game_dir / "Data"),
            f'"{self.game_dir / "Save"}"',
            f"'{self.game_dir / 'Data'}'",
        ):
            code, out, err = self._run_cli(["vxace", "summary", raw_dir, "--json"])
            self.assertEqual(code, 0, (raw_dir, err))
            summary = json.loads(out)
            self.assertTrue(summary["valid"], raw_dir)
            self.assertEqual(summary["game_dir"], str(self.game_dir.resolve()), raw_dir)

        # 普通非游戏目录 misc/data 不得误回退至父目录
        misc_data = self.root / "plain_holder" / "data"
        misc_data.mkdir(parents=True)
        self.assertEqual(rpg_cli._normalize_cli_game_dir(str(misc_data)), misc_data.resolve())

        # 2. Windows UNC / 设备路径必须在调用 Path.resolve() 之前即抛 ValueError 拦截
        unc_inputs = (
            r"\\attacker.invalid\share\game",
            "//attacker.invalid/share/game",
            r"\\?\UNC\attacker.invalid\share\game",
            r"\\.\pipe\rpg_pipe",
            r'"\\attacker.invalid\share\game"',
        )
        with patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")):
            for bad_unc in unc_inputs:
                with self.assertRaises(ValueError):
                    rpg_cli._normalize_cli_game_dir(bad_unc)
                code, out, err = self._run_cli(["vxace", "summary", bad_unc, "--json"])
                self.assertEqual(code, 1, (bad_unc, out, err))
                payload = json.loads(out)
                self.assertFalse(payload["ok"])
                self.assertIn("unc", payload["error"].lower())

        # 3. 原版根目录存档布局（save_in_root=True）与帮助文案兼容两种布局
        root_game = self.root / "RootLayoutVxAce"
        _build_synthetic_database(root_game / "Data")
        (root_game / "Save01.rvdata2").write_bytes(
            _build_standard_save_bytes(gold=555, map_id=1, x=2, y=3)
        )
        code, txt_out, err = self._run_cli(["vxace", "summary", str(root_game)])
        self.assertEqual(code, 0, err)
        self.assertIn("根目录布局", txt_out)
        self.assertIn("Save01.rvdata2", txt_out)

        parser = rpg_cli.build_parser()
        sum_help = parser._subparsers._group_actions[0].choices["vxace"]._subparsers._group_actions[0].choices["summary"].format_help()
        wash_help = parser._subparsers._group_actions[0].choices["vxace"]._subparsers._group_actions[0].choices["wash"].format_help()
        self.assertIn("根目录", sum_help)
        self.assertIn("根目录", wash_help)

    def test_vxace_map_meta_routes_goal_and_errors(self) -> None:
        _build_synthetic_map_files(self.data_dir)
        (self.game_dir / "Game.exe").write_bytes(b"VX_EXE")

        # 1. 不带 --start：输出地图元数据、传送点与事件概要（文本 + --json）
        code, out, err = self._run_cli(["vxace", "map", str(self.game_dir), "1"])
        self.assertEqual(code, 0, err)
        self.assertIn("地图 #1 伊利亚斯维尔", out)
        self.assertIn("新手村广场", out)
        self.assertIn("6x5", out)
        self.assertIn("前往迷宫", out)
        self.assertIn("补给宝箱", out)

        code, out, err = self._run_cli(
            ["vxace", "map", f'"{self.game_dir / "Game.exe"}"', "1", "--json"]
        )
        self.assertEqual(code, 0, err)
        meta = json.loads(out)
        self.assertEqual(meta["map_id"], 1)
        self.assertEqual(meta["map_name"], "伊利亚斯维尔")
        self.assertEqual(meta["width"], 6)
        self.assertEqual(meta["height"], 5)
        self.assertEqual(meta["tileset_id"], 1)
        self.assertEqual(meta["transfers_total"], 1)
        self.assertEqual(meta["event_count"], 2)

        # 2. 带 --start：调用 analyze_map_routes（文本 + --json），兼容 Data/ 子目录回退
        code, out, err = self._run_cli(
            ["vxace", "map", str(self.game_dir / "Data"), "1", "--start", "1,1"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("传送出口: 1/1 可达", out)
        self.assertIn("E#1", out)
        self.assertIn("5 步", out)

        code, out, err = self._run_cli(
            ["vxace", "map", str(self.game_dir), "1", "--start", "1,1", "--json"]
        )
        self.assertEqual(code, 0, err)
        routes_data = json.loads(out)
        self.assertEqual(routes_data["transfers_total"], 1)
        self.assertTrue(routes_data["transfers"][0]["reachable"])
        self.assertEqual(routes_data["transfers"][0]["steps"], 5)

        # 3. 带 --start 与 --goal：最短路绕开 (2, 1) 墙体
        code, out, err = self._run_cli(
            ["vxace", "map", str(self.game_dir), "1", "--start", "1,1", "--goal", "4,1"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("目标路线: (1, 1) -> (4, 1) | 可达 | 5 步", out)
        self.assertIn("分步:", out)

        code, out, err = self._run_cli(
            ["vxace", "map", str(self.game_dir), "1", "--start", "1,1", "--goal", "4,1", "--json"]
        )
        self.assertEqual(code, 0, err)
        goal_data = json.loads(out)
        self.assertTrue(goal_data["reachable"])
        self.assertEqual(goal_data["steps"], 5)
        self.assertEqual(goal_data["goal"], [4, 1])

        # 4. 仅传 --goal 缺 --start -> 清晰报错
        code, out, err = self._run_cli(
            ["vxace", "map", str(self.game_dir), "1", "--goal", "4,1", "--json"]
        )
        self.assertEqual(code, 1)
        self.assertIn("--start", json.loads(out)["error"])

        # 5. 非法坐标与 UNC 路径拦截
        for bad_args in (
            ["vxace", "map", str(self.game_dir), "1", "--start", "-1,1"],
            ["vxace", "map", str(self.game_dir), "1", "--start", "a,b"],
            ["vxace", "map", str(self.game_dir), "1", "--start", "1,2,3"],
            ["vxace", "map", str(self.game_dir), "1", "--start", "1,1", "--goal", "1, 2"],
            ["vxace", "map", str(self.game_dir), "0"],
        ):
            code, out, err = self._run_cli([*bad_args, "--json"])
            self.assertEqual(code, 1, (bad_args, out, err))
            self.assertFalse(json.loads(out)["ok"])

        with patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")):
            code, out, err = self._run_cli(
                ["vxace", "map", r"\\attacker.invalid\share\game", "1", "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())

        # 6. 无 jizaihou 环境下离线 vxace map 仍完全可用
        script = r"""
import json, sys
sys.modules["jizaihou"] = None
from jizai_rpg import cli
rc = cli.main(["vxace", "map", sys.argv[1], "1", "--start", "1,1", "--goal", "4,1", "--json"])
raise SystemExit(rc)
"""
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script, str(self.game_dir)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sub_res = json.loads(proc.stdout)
        self.assertTrue(sub_res["reachable"])
        self.assertEqual(sub_res["steps"], 5)
        self.assertNotIn("ResourceWarning", proc.stderr)

    def test_vxace_live_cli_mocked_probe_pid_resolution_route_and_errors(self) -> None:
        from jizai_rpg import vxace_live
        from jizai_rpg.vxace_map import analyze_map_routes

        _build_synthetic_map_files(self.data_dir)
        (self.game_dir / "Game.exe").write_bytes(b"VX_EXE")

        created_probes: list[object] = []

        class FakeCliLiveProbe:
            def __init__(self, pid: int, *, game_dir: Path | None = None) -> None:
                self.pid = pid
                self.game_dir = game_dir
                self.entered = False
                self.closed = False
                self.calls: list[tuple[bool, tuple[int, int] | None]] = []
                created_probes.append(self)

            def __enter__(self) -> FakeCliLiveProbe:
                self.entered = True
                return self

            def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
                self.closed = True

            def get_overview(
                self,
                *,
                include_route: bool = False,
                goal: tuple[int, int] | None = None,
            ) -> dict[str, object]:
                self.calls.append((include_route, goal))
                route = None
                if include_route and self.game_dir is not None:
                    route = analyze_map_routes(self.game_dir, 1, (1, 1), goal=goal)
                return {
                    "engine": "vxace",
                    "mode": "live_native",
                    "pid": self.pid,
                    "game_dir": str(self.game_dir),
                    "layout_source": "save",
                    "map": {
                        "found": True,
                        "map_id": 1,
                        "map_name": "伊利亚斯维尔",
                        "display_x": 0.0,
                        "display_y": 0.0,
                        "tileset_id": 1,
                    },
                    "player": {
                        "found": True,
                        "source": "live_player_memory",
                        "x": 1,
                        "y": 1,
                        "direction": 6,
                        "move_speed": 4,
                    },
                    "party": {
                        "found": True,
                        "gold": 4321,
                        "steps": 88,
                        "in_battle": False,
                    },
                    "route": route,
                }

        # 1. 自动探测 1 个进程 + 文本与 --json + 引号与 Game.exe 回退
        with (
            patch.object(
                vxace_live,
                "find_vxace_processes",
                return_value=[{"pid": 2345, "name": "Game.exe", "exe_path": "C:\\Mock\\Game.exe"}],
            ) as mock_finder,
            patch.object(vxace_live, "VxAceLiveProbe", FakeCliLiveProbe),
        ):
            code, out, err = self._run_cli(
                ["vxace", "live", f'"{self.game_dir / "Game.exe"}"']
            )
            self.assertEqual(code, 0, err)
            self.assertIn("PID: 2345", out)
            self.assertIn("#1 伊利亚斯维尔", out)
            self.assertIn("(1, 1)", out)
            self.assertIn("live_player_memory", out)
            self.assertIn("金币: 4321 | 步数: 88", out)
            mock_finder.assert_called_once()
            probe = created_probes[-1]
            self.assertTrue(probe.entered and probe.closed)
            self.assertEqual(probe.game_dir, self.game_dir.resolve())
            self.assertEqual(probe.calls, [(False, None)])

            # 带 --route（文本输出含传送出口与分步摘要）
            code, out, err = self._run_cli(["vxace", "live", str(self.game_dir), "--route"])
            self.assertEqual(code, 0, err)
            self.assertIn("传送出口: 1/1 可达", out)
            self.assertIn("E#1", out)
            self.assertIn("5 步", out)

            # 带 --route --goal 4,1 --json
            code, out, err = self._run_cli(
                ["vxace", "live", str(self.game_dir), "--route", "--goal", "4,1", "--json"]
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(out)
            self.assertEqual(payload["pid"], 2345)
            self.assertEqual(payload["party"]["gold"], 4321)
            self.assertTrue(payload["route"]["reachable"])
            self.assertEqual(payload["route"]["steps"], 5)
            self.assertEqual(created_probes[-1].calls, [(True, (4, 1))])

        # 2. 显式 --pid 不调用 find_vxace_processes
        with (
            patch.object(
                vxace_live,
                "find_vxace_processes",
                side_effect=AssertionError("find_vxace_processes must not be called when --pid given"),
            ),
            patch.object(vxace_live, "VxAceLiveProbe", FakeCliLiveProbe),
        ):
            code, out, err = self._run_cli(
                ["vxace", "live", str(self.game_dir), "--pid", "7788", "--json"]
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(json.loads(out)["pid"], 7788)

        # 3. 0 个进程 / 多个进程错误分支
        with patch.object(vxace_live, "find_vxace_processes", return_value=[]):
            code, out, err = self._run_cli(["vxace", "live", str(self.game_dir)])
            self.assertEqual(code, 1)
            self.assertIn("错误:", err)
            self.assertIn("--pid", err)

        with patch.object(
            vxace_live,
            "find_vxace_processes",
            return_value=[
                {"pid": 1001, "name": "Game.exe", "exe_path": ""},
                {"pid": 2002, "name": "Game.exe", "exe_path": ""},
            ],
        ):
            code, out, err = self._run_cli(["vxace", "live", str(self.game_dir), "--json"])
            self.assertEqual(code, 1)
            err_msg = json.loads(out)["error"]
            self.assertIn("1001", err_msg)
            self.assertIn("2002", err_msg)
            self.assertIn("--pid", err_msg)

        # 4. 非法 --pid / --goal / VxAceLiveError / UNC 拦截
        for bad_args in (
            ["vxace", "live", str(self.game_dir), "--pid", "0"],
            ["vxace", "live", str(self.game_dir), "--pid", "-5"],
            ["vxace", "live", str(self.game_dir), "--pid", "4294967296"],
            ["vxace", "live", str(self.game_dir), "--pid", "1234", "--goal", "-1,2"],
            ["vxace", "live", str(self.game_dir), "--pid", "1234", "--goal", "1,2,3"],
            ["vxace", "live", str(self.game_dir), "--pid", "1234", "--goal", "abc"],
        ):
            code, out, err = self._run_cli([*bad_args, "--json"])
            self.assertEqual(code, 1, (bad_args, out, err))
            self.assertFalse(json.loads(out)["ok"])

        with patch.object(
            vxace_live,
            "VxAceLiveProbe",
            side_effect=vxace_live.VxAceLiveError("jizaihou unavailable"),
        ):
            code, out, err = self._run_cli(["vxace", "live", str(self.game_dir), "--pid", "1234"])
            self.assertEqual(code, 1)
            self.assertIn("jizaihou unavailable", err)
            self.assertNotIn("Traceback", err)

        with (
            patch.object(Path, "resolve", side_effect=AssertionError("Path.resolve must not run on UNC")),
            patch.object(
                vxace_live,
                "find_vxace_processes",
                side_effect=AssertionError("must not probe processes on UNC game_dir"),
            ),
        ):
            code, out, err = self._run_cli(
                ["vxace", "live", r"\\attacker.invalid\share\game", "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())

        # 5. 省略 game_dir 时自动从 find_vxace_processes 提取 resolved_game_dir（含 MTool 联接标记）
        with (
            patch.object(
                vxace_live,
                "find_vxace_processes",
                return_value=[
                    {
                        "pid": 4455,
                        "name": "Game.exe",
                        "exe_path": r"C:\MTool_Tmp\abc\Game.exe",
                        "game_dir": r"C:\MTool_Tmp\abc",
                        "resolved_game_dir": str(self.game_dir.resolve()),
                        "via_symlink_wrapper": True,
                    }
                ],
            ),
            patch.object(vxace_live, "VxAceLiveProbe", FakeCliLiveProbe),
        ):
            code, out, err = self._run_cli(["vxace", "live", "--route", "--json"])
            self.assertEqual(code, 0, err)
            auto_payload = json.loads(out)
            self.assertEqual(auto_payload["pid"], 4455)
            self.assertTrue(auto_payload["via_symlink_wrapper"])
            self.assertEqual(auto_payload["game_dir"], str(self.game_dir.resolve()))
            self.assertTrue(auto_payload["route"]["transfers"][0]["reachable"])

    def test_vxace_scout_cli_offline_live_ce_and_errors(self) -> None:
        from jizai_rpg import vxace_live

        _build_synthetic_map_files(self.data_dir)
        (self.data_dir / "CommonEvents.rvdata2").write_bytes(
            dump_marshal(
                [
                    None,
                    RubyObject(
                        "RPG::CommonEvent",
                        {
                            "@id": 0,
                            "@name": "下标公共事件",
                            "@trigger": 0,
                            "@switch_id": 0,
                            "@list": [
                                RubyObject(
                                    "RPG::EventCommand",
                                    {"@code": 401, "@indent": 0, "@parameters": ["测试公共事件文本"]},
                                ),
                                RubyObject("RPG::EventCommand", {"@code": 0, "@indent": 0, "@parameters": []}),
                            ],
                        },
                    ),
                ]
            )
        )

        # 1. 离线 scout（文本与 --json），带 --start、--query、--save auto、--ce
        code, out, err = self._run_cli(
            [
                "vxace",
                "scout",
                str(self.game_dir),
                "--map",
                "1",
                "--start",
                "1,1",
                "--depth",
                "1",
                "--query",
                "宝箱",
                "--save",
                "auto",
                "--ce",
                "1",
            ]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("VX Ace 只读事件侦察", out)
        self.assertIn("补给宝箱", out)
        self.assertIn("CE#1 下标公共事件", out)

        code, out, err = self._run_cli(
            [
                "vxace",
                "scout",
                str(self.game_dir),
                "--map",
                "1",
                "--start",
                "1,1",
                "--depth",
                "1",
                "--query",
                "宝箱",
                "--save",
                "auto",
                "--ce",
                "1",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["start_map_id"], 1)
        self.assertEqual(payload["matched_events_count"], 1)
        self.assertTrue(payload["maps"][0]["events"][0]["route"]["reachable"])
        self.assertEqual(payload["common_events"][0]["matched_by"], "index")

        # 2. --live 模式省略 game_dir 自动从进程发现真实只读目录并侦察当前地图
        class _FakeScoutProbe:
            def __init__(self, pid: int, *, game_dir: Path | None = None) -> None:
                self.pid = pid
                self.game_dir = game_dir

            def __enter__(self) -> _FakeScoutProbe:
                return self

            def __exit__(self, *_args: object) -> None:
                pass

            def get_overview(self, *, include_route: bool = False) -> dict[str, object]:
                return {
                    "map": {"found": True, "map_id": 1, "map_name": "伊利亚斯维尔"},
                    "player": {"found": True, "x": 1, "y": 1},
                    "party": {"found": True, "gold": 999, "steps": 12},
                }

        with (
            patch.object(
                vxace_live,
                "find_vxace_processes",
                return_value=[
                    {
                        "pid": 6060,
                        "name": "Game.exe",
                        "exe_path": r"C:\MTool_Tmp\xyz\Game.exe",
                        "game_dir": r"C:\MTool_Tmp\xyz",
                        "resolved_game_dir": str(self.game_dir.resolve()),
                        "via_symlink_wrapper": True,
                    }
                ],
            ),
            patch.object(vxace_live, "VxAceLiveProbe", _FakeScoutProbe),
        ):
            code, out, err = self._run_cli(
                ["vxace", "scout", "--live", "--depth", "0", "--query", "宝箱", "--json"]
            )
            self.assertEqual(code, 0, err)
            live_res = json.loads(out)
            self.assertEqual(live_res["live"]["pid"], 6060)
            self.assertTrue(live_res["live"]["via_symlink_wrapper"])
            self.assertEqual(live_res["start"], [1, 1])
            self.assertEqual(live_res["matched_events_count"], 1)

        # 3. 互斥/缺失/非法参数与 UNC 路径拦截
        for bad_args in (
            ["vxace", "scout", str(self.game_dir)],
            ["vxace", "scout", str(self.game_dir), "--map", "1", "--live"],
            ["vxace", "scout", str(self.game_dir), "--map", "1", "--pid", "123"],
            ["vxace", "scout", "--map", "1"],
            ["vxace", "scout", str(self.game_dir), "--ce", "0"],
            ["vxace", "scout", str(self.game_dir), "--ce", "abc"],
        ):
            code, out, err = self._run_cli([*bad_args, "--json"])
            self.assertEqual(code, 1, (bad_args, out, err))
            self.assertFalse(json.loads(out)["ok"])

        with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
            code, out, err = self._run_cli(
                ["vxace", "scout", r"\\attacker.invalid\share\game", "--map", "1", "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())

    def test_vxace_doctor_cli_text_json_live_discovery_and_guards(self) -> None:
        from jizai_rpg import vxace_live

        _build_synthetic_map_files(self.data_dir)
        # 构造一个最小 32 位 PE（未开启 LAA，Characteristics=0x0102）和 errors.txt
        dos_hdr = bytearray(64)
        dos_hdr[0:2] = b"MZ"
        struct.pack_into("<I", dos_hdr, 0x3C, 64)
        pe_hdr = b"PE\x00\x00" + struct.pack("<HHIIIHH", 0x014C, 1, 0, 0, 0, 2, 0x0102) + struct.pack("<H", 0x010B)
        (self.game_dir / "Game.exe").write_bytes(bytes(dos_hdr) + pe_hdr)
        (self.game_dir / "errors.txt").write_text(
            "Script 'Main' line 42: FiberError occurred.\n  dead fiber called\n",
            encoding="utf-8",
        )

        # 1. --no-live 离线体检（文本 + --json + 引号与 Game.exe 回退 + --save）
        code, txt_out, err = self._run_cli(
            ["vxace", "doctor", f'"{self.game_dir / "Game.exe"}"', "--save", "Save01.rvdata2", "--no-live"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("VX Ace 运行体检", txt_out)
        self.assertIn("未开启", txt_out)
        self.assertIn("FiberError", txt_out)
        self.assertIn("已跳过 (--no-live)", txt_out)

        code, json_out, err = self._run_cli(
            ["vxace", "doctor", str(self.game_dir), "--save", "Save01.rvdata2", "--no-live", "--json"]
        )
        self.assertEqual(code, 0, err)
        rep = json.loads(json_out)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["summary_level"], "warn")
        self.assertTrue(rep["laa"]["needs_laa_patch"])
        self.assertEqual(rep["save_map"]["save_name"], "Save01.rvdata2")
        self.assertTrue(rep["errors_log"]["exists"])
        self.assertTrue(rep["live"]["skipped"])

        # 2. 省略 game_dir 时自动从运行中进程只读解析目录（并可注入空进程探针）
        with (
            patch.object(
                vxace_live,
                "find_vxace_processes",
                return_value=[
                    {
                        "pid": 8080,
                        "name": "Game.exe",
                        "game_dir": str(self.game_dir.resolve()),
                        "resolved_game_dir": str(self.game_dir.resolve()),
                        "via_symlink_wrapper": False,
                    }
                ],
            ),
            patch("jizai_rpg.vxace_doctor._default_windows_process_probe", return_value=[]),
        ):
            code, out, err = self._run_cli(["vxace", "doctor", "--json"])
            self.assertEqual(code, 0, err)
            auto_rep = json.loads(out)
            self.assertEqual(auto_rep["game_dir"], str(self.game_dir.resolve()))
            self.assertFalse(auto_rep["live"]["running"])

        # 3. 安全与参数边界：--no-live 缺 game_dir、非法 --save、UNC 拦截
        code, out, _ = self._run_cli(["vxace", "doctor", "--no-live", "--json"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        code, out, _ = self._run_cli(
            ["vxace", "doctor", str(self.game_dir), "--save", "../bad.rvdata2", "--no-live", "--json"]
        )
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
            code, out, _ = self._run_cli(
                ["vxace", "doctor", r"\\attacker.invalid\share\game", "--no-live", "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())


class TestCliUiEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.game_dir = self.root / "UiVxAceGame"
        _build_synthetic_database(self.game_dir / "Data")
        save_dir = self.game_dir / "Save"
        save_dir.mkdir(parents=True, exist_ok=True)
        (save_dir / "Save01.rvdata2").write_bytes(_build_standard_save_bytes(gold=777, map_id=1, x=2, y=3))

    def _spawn_ui(self, extra_args: list[str]) -> tuple[subprocess.Popen[str], str, int, str]:
        home_dir = self.root / f"home_{time.monotonic_ns()}"
        env = {
            **os.environ,
            "PYTHONPATH": str(REPO_ROOT),
            "JIZAIHOU_DISABLE_PLUGINS": "0",
            "JIZAIHOU_DISABLED_PLUGINS": "",
            "PYTHONUNBUFFERED": "1",
        }
        cmd = [
            sys.executable,
            "-B",
            "-W",
            "error::ResourceWarning",
            "-m",
            "jizai_rpg.cli",
            "ui",
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--no-browser",
            "--home",
            str(home_dir),
            *extra_args,
        ]
        popen_kwargs: dict[str, object] = {
            "cwd": str(REPO_ROOT),
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(cmd, **popen_kwargs)  # type: ignore[arg-type]

        line = ""
        deadline = time.monotonic() + 15.0
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            line = proc.stdout.readline()
            if line.strip():
                break
            time.sleep(0.05)

        if not line.strip():
            stderr_text = proc.stderr.read() if proc.stderr else ""
            proc.kill()
            proc.wait(timeout=5)
            self.fail(f"jizai-rpg ui did not print URL within timeout. stderr:\n{stderr_text}")

        host, port, token = _extract_url_and_token(line)
        return proc, host, port, token

    def _stop_proc(self, proc: subprocess.Popen[str]) -> str:
        try:
            if proc.poll() is None:
                if os.name == "nt":
                    proc.terminate()
                else:
                    proc.terminate()
            _, stderr_text = proc.communicate(timeout=8)
            return stderr_text or ""
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    def test_ui_loopback_mounts_backend_assets_and_vxace_open(self) -> None:
        proc, host, port, token = self._spawn_ui([])
        try:
            # 1. GET /api/rpg/status -> 200
            status_code, _, raw = _http_call(host, port, "GET", "/api/rpg/status", token=token)
            self.assertEqual(status_code, 200, raw)
            status_data = json.loads(raw.decode("utf-8"))
            self.assertEqual(status_data["plugin"], "rpg_studio")
            self.assertFalse(status_data["vxace"]["loaded"])

            # 2. GET /ext/rpg_studio/rpg.js -> 200
            js_code, js_headers, js_raw = _http_call(host, port, "GET", "/ext/rpg_studio/rpg.js")
            self.assertEqual(js_code, 200)
            self.assertEqual(js_headers.get("Content-Type"), "text/javascript; charset=utf-8")
            self.assertIn(b"export function activate", js_raw)

            # 3. POST /api/rpg/vxace/open -> 200
            open_code, _, open_raw = _http_call(
                host,
                port,
                "POST",
                "/api/rpg/vxace/open",
                token=token,
                body={"game_dir": str(self.game_dir)},
            )
            self.assertEqual(open_code, 200, open_raw)
            opened = json.loads(open_raw.decode("utf-8"))
            self.assertTrue(opened["ok"])
            self.assertEqual(opened["game_title"], "洁净室幻想录")
            self.assertEqual(opened["save_count"], 1)
        finally:
            stderr_text = self._stop_proc(proc)
        self.assertNotIn("ResourceWarning", stderr_text)

    def test_ui_read_only_mode_issues_readonly_token(self) -> None:
        proc, host, port, ro_token = self._spawn_ui(["--read-only"])
        try:
            # 只读令牌可以读取 /api/rpg/status 和打开目录
            code, _, raw = _http_call(host, port, "GET", "/api/rpg/status", token=ro_token)
            self.assertEqual(code, 200, raw)

            code, _, raw = _http_call(host, port, "GET", "/api/ui/manifest", token=ro_token)
            self.assertEqual(code, 200, raw)
            manifest = json.loads(raw.decode("utf-8"))
            self.assertEqual(manifest["auth_role"], "read_only")
            self.assertTrue(manifest["read_only"])

            # 只读令牌调用写接口 /api/rpg/arm 被拒绝 403 readonly_token
            code, _, raw = _http_call(host, port, "POST", "/api/rpg/arm", token=ro_token, body={})
            self.assertEqual(code, 403, raw)
            self.assertEqual(json.loads(raw.decode("utf-8")), {"error": "readonly_token"})
        finally:
            stderr_text = self._stop_proc(proc)
        self.assertNotIn("ResourceWarning", stderr_text)

    def test_ui_in_process_graceful_shutdown_zero_resource_warning(self) -> None:
        """在进程内触发正常退出路径，确认 workbench 与 engine 均干净关闭、零 ResourceWarning。"""
        from jizaihou.bridges.web_ui import JizaiWebWorkbench
        from jizaihou.engine import JizaiEngine

        captured: list[JizaiWebWorkbench] = []
        orig_enter = JizaiWebWorkbench.__enter__

        def _spy_enter(self_wb: JizaiWebWorkbench) -> JizaiWebWorkbench:
            wb = orig_enter(self_wb)
            captured.append(wb)
            return wb

        buf = io.StringIO()
        engine = JizaiEngine(home=self.root / "inproc_home", load_plugins=False, drivers=[])
        result_holder: list[int] = []

        def _worker() -> None:
            with patch.object(JizaiWebWorkbench, "__enter__", _spy_enter), redirect_stdout(buf):
                rc = rpg_cli.main(["ui", "--host", "127.0.0.1", "--port", "0", "--no-browser"], engine=engine)
                result_holder.append(rc)

        try:
            with (
                patch.dict(
                    os.environ,
                    {"JIZAIHOU_DISABLE_PLUGINS": "0", "JIZAIHOU_DISABLED_PLUGINS": ""},
                ),
                patch("jizaihou.bridges.web_ui._BUILTIN_UI_PLUGINS", ()),
            ):
                t = threading.Thread(target=_worker, daemon=True)
                t.start()
                deadline = time.monotonic() + 5.0
                while not captured and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertEqual(len(captured), 1)
                wb = captured[0]
                # 发一次真实请求后再优雅 stop
                code, _, raw = _http_call(wb.host, wb.port, "GET", "/api/rpg/status", token=wb.token)
                self.assertEqual(code, 200, raw)
                wb.stop()
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())
                self.assertEqual(result_holder, [0])
        finally:
            engine.close()

        self.assertIn("http://127.0.0.1:", buf.getvalue())
        self.assertIn("panel=rpg_studio", buf.getvalue())

    def test_ui_missing_jizaihou_prints_friendly_guide_without_traceback(self) -> None:
        script = r"""
import sys
sys.modules["jizaihou"] = None
sys.modules["jizaihou.bridges"] = None
sys.modules["jizaihou.bridges.web_ui"] = None
sys.modules["jizaihou.engine"] = None
from jizai_rpg import cli
raise SystemExit(cli.main(["ui", "--no-browser"]))
"""
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
        proc = subprocess.run(
            [sys.executable, "-B", "-W", "error::ResourceWarning", "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout.strip(), "")
        self.assertIn("jizaihou", proc.stderr)
        self.assertIn("安装", proc.stderr)
        self.assertIn('pip install --no-deps "git+https://github.com/zanex-dev/jizaihou.git"', proc.stderr)
        self.assertIn("uv pip install", proc.stderr)
        self.assertNotIn("  pip install jizaihou\n", proc.stderr)
        self.assertIn("jizai-rpg vxace", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn("ResourceWarning", proc.stderr)


class TestCliBackupCommands(unittest.TestCase):
    """覆盖 `jizai-rpg backup status|config|run|list|restore|watch` 端到端链路与安全边界。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home_dir = self.root / "jizai_home"

        # VX Ace 夹具
        self.vx_dir = self.root / "VxBackupGame"
        _build_synthetic_database(self.vx_dir / "Data")
        (self.vx_dir / "Save").mkdir(parents=True, exist_ok=True)
        self.vx_save1 = self.vx_dir / "Save" / "Save01.rvdata2"
        self.vx_save1.write_bytes(_build_standard_save_bytes(gold=500, map_id=1, x=3, y=4))
        self.vx_auto = self.vx_dir / "Save" / "AutoSave.rvdata2"
        self.vx_auto.write_bytes(_build_standard_save_bytes(gold=600, map_id=1, x=4, y=5))

        # MZ 夹具
        self.mz_dir = self.root / "MzBackupGame"
        (self.mz_dir / "data").mkdir(parents=True, exist_ok=True)
        (self.mz_dir / "js").mkdir(parents=True, exist_ok=True)
        (self.mz_dir / "save").mkdir(parents=True, exist_ok=True)
        (self.mz_dir / "data" / "System.json").write_text(
            json.dumps({"gameTitle": "MZ自动备份测试"}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.mz_dir / "js" / "rmmz_core.js").write_text("// rmmz\n", encoding="utf-8")
        self.mz_save1 = self.mz_dir / "save" / "file1.rmmzsave"
        self.mz_save1.write_bytes(b"MZ_SAVE_V1_DATA")

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            code = rpg_cli.main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_backup_status_config_run_list_restore_vxace_and_mz(self) -> None:
        home_arg = ["--home", str(self.home_dir)]

        # 1. status 默认关闭、零写盘（文本 & JSON）
        code, out, err = self._run_cli(["backup", "status", str(self.vx_dir), *home_arg])
        self.assertEqual(code, 0, err)
        self.assertIn("已关闭（默认）", out)
        self.assertFalse(self.home_dir.exists())

        code, out, err = self._run_cli(["backup", "status", str(self.vx_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        st0 = json.loads(out)
        self.assertTrue(st0["ok"])
        self.assertFalse(st0["enabled"])
        self.assertEqual(st0["engine"], "vxace")
        self.assertEqual(st0["save_count"], 2)
        self.assertFalse((self.home_dir / "rpg_auto_backup.json").exists())

        # 2. config --enable + 自定义配额 + 持久化至 <home>/rpg_auto_backup.json
        code, out, err = self._run_cli(
            [
                "backup",
                "config",
                str(self.vx_dir),
                *home_arg,
                "--enable",
                "--interval",
                "2",
                "--max-snapshots",
                "12",
                "--max-total-mb",
                "64",
                "--no-include-autosave",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        cfg1 = json.loads(out)
        self.assertTrue(cfg1["enabled"])
        self.assertEqual(cfg1["policy"]["interval_sec"], 2.0)
        self.assertEqual(cfg1["policy"]["max_snapshots"], 12)
        self.assertEqual(cfg1["policy"]["max_total_mb"], 64)
        self.assertFalse(cfg1["policy"]["include_autosave"])
        self.assertTrue((self.home_dir / "rpg_auto_backup.json").is_file())

        # 再用 --disable 关闭
        code, out, err = self._run_cli(
            ["backup", "config", str(self.vx_dir), *home_arg, "--disable", "--json"]
        )
        self.assertEqual(code, 0, err)
        self.assertFalse(json.loads(out)["enabled"])

        # 3. run 手动快照（遵从 include_autosave=False 仅快照 Save01；二次运行去重跳过）
        code, out, err = self._run_cli(["backup", "run", str(self.vx_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        run1 = json.loads(out)
        self.assertEqual(run1["created_count"], 1)
        self.assertEqual(run1["created"][0]["save_name"], "Save01.rvdata2")
        snap_id = run1["created"][0]["snapshot_id"]
        self.assertFalse((self.vx_dir / "_versions").exists())
        self.assertFalse((self.vx_dir / "Save" / "_versions").exists())

        code, out, err = self._run_cli(["backup", "run", str(self.vx_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["created_count"], 0)

        # 4. list（文本 & JSON & --save 筛选）
        code, out, err = self._run_cli(
            ["backup", "list", str(self.vx_dir), *home_arg, "--save", "Save01.rvdata2"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn(snap_id, out)

        code, out, err = self._run_cli(
            ["backup", "list", str(self.vx_dir), *home_arg, "--json"]
        )
        self.assertEqual(code, 0, err)
        lst = json.loads(out)
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["snapshots"][0]["snapshot_id"], snap_id)

        # 5. 修改存档后 restore：默认干跑(--dry-run)不写盘，--apply 才写盘并留 pre_restore
        orig_bytes = self.vx_save1.read_bytes()
        mutated_bytes = _build_standard_save_bytes(gold=99999, map_id=1, x=3, y=4)
        self.vx_save1.write_bytes(mutated_bytes)

        code, out, err = self._run_cli(
            ["backup", "restore", str(self.vx_dir), snap_id, *home_arg, "--dry-run", "--json"]
        )
        self.assertEqual(code, 0, err)
        dry_res = json.loads(out)
        self.assertTrue(dry_res["dry_run"])
        self.assertFalse(dry_res["restored"])
        self.assertEqual(self.vx_save1.read_bytes(), mutated_bytes)

        code, out, err = self._run_cli(
            ["backup", "restore", str(self.vx_dir), snap_id, *home_arg, "--apply", "--json"]
        )
        self.assertEqual(code, 0, err)
        app_res = json.loads(out)
        self.assertFalse(app_res["dry_run"])
        self.assertTrue(app_res["restored"])
        self.assertIsNotNone(app_res["pre_restore_snapshot_id"])
        self.assertEqual(self.vx_save1.read_bytes(), orig_bytes)

        # 6. MZ 目录端到端 run -> modify -> restore --apply（支持带引号路径与子目录回退）
        mz_orig = self.mz_save1.read_bytes()
        code, out, err = self._run_cli(
            ["backup", "run", f'"{self.mz_dir / "save"}"', *home_arg, "--json"]
        )
        self.assertEqual(code, 0, err)
        mz_run = json.loads(out)
        self.assertEqual(mz_run["engine"], "mz")
        self.assertEqual(mz_run["created_count"], 1)
        mz_snap_id = mz_run["created"][0]["snapshot_id"]

        self.mz_save1.write_bytes(b"MZ_SAVE_V2_MODIFIED")
        code, out, err = self._run_cli(
            ["backup", "restore", str(self.mz_dir), mz_snap_id, *home_arg, "--apply"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("已恢复", out)
        self.assertEqual(self.mz_save1.read_bytes(), mz_orig)

    def test_backup_watch_and_security_guards(self) -> None:
        home_arg = ["--home", str(self.home_dir)]

        # 1. 未启用且未传 --enable 时 watch 拒绝默认启动（强制默认关闭原则）
        code, out, err = self._run_cli(
            ["backup", "watch", str(self.mz_dir), *home_arg, "--json"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out).get("code"), "auto_backup_disabled")

        # 2. watch --once 单次扫描即退出
        code, out, err = self._run_cli(
            ["backup", "watch", str(self.mz_dir), *home_arg, "--once", "--json"]
        )
        self.assertEqual(code, 0, err)
        once_res = json.loads(out)
        self.assertEqual(once_res["mode"], "once")
        self.assertEqual(once_res["created_count"], 1)

        # 3. watch --enable --duration 0.35 真实守护捕获变动后干净停机（零 ResourceWarning）
        self.mz_save1.write_bytes(b"MZ_WATCH_NEW_CONTENT")
        code, out, err = self._run_cli(
            [
                "backup",
                "watch",
                str(self.mz_dir),
                *home_arg,
                "--enable",
                "--interval",
                "1",
                "--duration",
                "0.35",
                "--json",
            ]
        )
        self.assertEqual(code, 0, err)
        w_res = json.loads(out)
        self.assertEqual(w_res["mode"], "watch")
        self.assertFalse(w_res["watcher_running"])
        self.assertGreaterEqual(w_res["snapshot_count"], 2)

        # 4. 安全边界：UNC 路径不触碰 resolve；--backup-root 位于 game_dir 内被拒绝
        with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
            code, out, err = self._run_cli(
                ["backup", "status", r"\\attacker.invalid\share\game", "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())

        code, out, err = self._run_cli(
            [
                "backup",
                "run",
                str(self.mz_dir),
                "--backup-root",
                str(self.mz_dir / "_versions"),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out).get("code"), "invalid_backup_root")

    def test_backup_diff_cli_vxace_semantic_mz_meta_and_guards(self) -> None:
        home_arg = ["--home", str(self.home_dir)]

        # 1. VX Ace: 拍摄快照 A -> 修改金币与坐标 -> diff A vs 当前（文本 & JSON）-> 拍快照 B -> diff A vs B
        code, out, err = self._run_cli(["backup", "run", str(self.vx_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        snap_a = next(
            s["snapshot_id"] for s in json.loads(out)["created"] if s["save_name"] == "Save01.rvdata2"
        )

        self.vx_save1.write_bytes(_build_standard_save_bytes(gold=2500, map_id=12, x=9, y=8))
        code, txt_out, err = self._run_cli(["backup", "diff", str(self.vx_dir), snap_a, *home_arg])
        self.assertEqual(code, 0, err)
        self.assertIn("快照对比 [vxace]", txt_out)
        self.assertIn("金币: 500 -> 2500 (+2000)", txt_out)

        code, json_out, err = self._run_cli(
            ["backup", "diff", str(self.vx_dir), snap_a, *home_arg, "--json"]
        )
        self.assertEqual(code, 0, err)
        diff_cur = json.loads(json_out)
        self.assertEqual(diff_cur["mode"], "snapshot_vs_current")
        self.assertTrue(diff_cur["semantic_available"])
        self.assertEqual(diff_cur["gold_delta"], 2000)

        code, out, err = self._run_cli(["backup", "run", str(self.vx_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        snap_b = next(
            s["snapshot_id"] for s in json.loads(out)["created"] if s["save_name"] == "Save01.rvdata2"
        )
        code, json_ab, err = self._run_cli(
            ["backup", "diff", str(self.vx_dir), snap_a, snap_b, "--max-changes", "50", *home_arg, "--json"]
        )
        self.assertEqual(code, 0, err)
        diff_ab = json.loads(json_ab)
        self.assertEqual(diff_ab["mode"], "snapshot_vs_snapshot")
        self.assertEqual(diff_ab["gold_delta"], 2000)

        # 2. MZ: 元信息对比（文本 & JSON）
        code, out, err = self._run_cli(["backup", "run", str(self.mz_dir), *home_arg, "--json"])
        self.assertEqual(code, 0, err)
        mz_snap = json.loads(out)["created"][0]["snapshot_id"]
        self.mz_save1.write_bytes(b"MZ_SAVE_V2_DIFF_LONGER_PAYLOAD")

        code, mz_txt, err = self._run_cli(["backup", "diff", str(self.mz_dir), mz_snap, *home_arg])
        self.assertEqual(code, 0, err)
        self.assertIn("快照对比 [mz]", mz_txt)
        self.assertIn("元信息对比", mz_txt)

        code, mz_json, err = self._run_cli(
            ["backup", "diff", str(self.mz_dir), mz_snap, *home_arg, "--json"]
        )
        self.assertEqual(code, 0, err)
        mz_diff = json.loads(mz_json)
        self.assertFalse(mz_diff["semantic_available"])
        self.assertFalse(mz_diff["same_bytes"])
        self.assertGreater(mz_diff["size_delta"], 0)

        # 3. 异常参数与安全边界
        code, out, _ = self._run_cli(
            ["backup", "diff", str(self.vx_dir), "20990101_missing", *home_arg, "--json"]
        )
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out).get("code"), "snapshot_not_found")

        code, out, _ = self._run_cli(
            ["backup", "diff", str(self.vx_dir), snap_a, "--max-changes", "0", *home_arg, "--json"]
        )
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["ok"])

        with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
            code, out, _ = self._run_cli(
                ["backup", "diff", r"\\attacker.invalid\share\game", snap_a, *home_arg, "--json"]
            )
            self.assertEqual(code, 1)
            self.assertIn("unc", json.loads(out)["error"].lower())


if __name__ == "__main__":
    unittest.main()
