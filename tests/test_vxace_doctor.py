"""`jizai_rpg.vxace_doctor` 纯只读 VX Ace 运行体检引擎单元测试。

全离线洁净室测试：
- 零第三方依赖、零 `jizaihou`、零 `ctypes`、零访问宿主机真实进程（全程注入 mock `process_probe`）；
- 覆盖 PE 4GB LAA 检测、UTF-8/CP932/GBK `errors.txt` 解析与中文归因、
  高密地图/并行事件/并行公共事件/地图缩放/存档膨胀诊断、mock 活进程内存/GDI/USER/DLL 告警、
  MTool 只读联接包装兼容，以及 UNC/设备路径与非法 symlink/junction 安全拦截。
"""

from __future__ import annotations

import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from jizai_rpg.marshal48 import RubyObject, RubySymbol, dump_marshal, dump_marshal_chunks
from jizai_rpg.vxace_doctor import (
    VxAceDoctorError,
    diagnose_live_process,
    diagnose_save_and_map,
    inspect_pe_laa,
    parse_errors_log,
    run_vxace_doctor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _build_synthetic_pe(
    *,
    machine: int = 0x014C,
    characteristics: int = 0x0102,
    opt_magic: int = 0x010B,
    e_lfanew: int = 0x80,
) -> bytes:
    """构造最小合法 DOS + PE32/PE32+ 可执行头字节。"""
    buf = bytearray(e_lfanew + 64)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    buf[e_lfanew : e_lfanew + 4] = b"PE\x00\x00"
    opt_size = 0xE0 if opt_magic == 0x010B else 0xF0
    struct.pack_into(
        "<HHIIIHH",
        buf,
        e_lfanew + 4,
        machine,
        1,
        0,
        0,
        0,
        opt_size,
        characteristics,
    )
    struct.pack_into("<H", buf, e_lfanew + 24, opt_magic)
    return bytes(buf)


def _make_map_event(
    ev_id: int,
    *,
    trigger: int = 0,
    character_name: str = "",
    switch1_valid: bool = False,
    switch1_id: int = 0,
) -> RubyObject:
    cond = RubyObject(
        "RPG::Event::Page::Condition",
        {
            "@switch1_valid": switch1_valid,
            "@switch1_id": switch1_id,
            "@switch2_valid": False,
            "@switch2_id": 1,
        },
    )
    graphic = RubyObject(
        "RPG::Event::Page::Graphic",
        {
            "@tile_id": 0,
            "@character_name": character_name,
            "@character_index": 0,
            "@direction": 2,
            "@pattern": 1,
        },
    )
    page = RubyObject(
        "RPG::Event::Page",
        {
            "@condition": cond,
            "@graphic": graphic,
            "@through": False,
            "@priority_type": 1,
            "@trigger": trigger,
            "@list": [],
        },
    )
    return RubyObject(
        "RPG::Event",
        {
            "@id": ev_id,
            "@name": f"EV{ev_id:03d}",
            "@x": ev_id % 20,
            "@y": (ev_id // 20) % 20,
            "@pages": [page],
        },
    )


def _make_map_bytes(
    *,
    width: int = 30,
    height: int = 25,
    tileset_id: int = 1,
    events: dict[int, RubyObject] | None = None,
    display_name: str = "Test Map",
) -> bytes:
    return dump_marshal(
        RubyObject(
            "RPG::Map",
            {
                "@display_name": display_name,
                "@tileset_id": tileset_id,
                "@width": width,
                "@height": height,
                "@scroll_type": 0,
                "@events": events or {},
            },
        )
    )


def _make_tilesets_bytes() -> bytes:
    return dump_marshal(
        [
            None,
            RubyObject("RPG::Tileset", {"@id": 1, "@name": "Field"}),
        ]
    )


def _make_common_events_bytes(specs: list[tuple[int, str, int, int]]) -> bytes:
    """specs: list of `(ce_id, name, trigger, switch_id)`."""
    arr: list[object] = [None]
    for ce_id, name, trigger, switch_id in specs:
        arr.append(
            RubyObject(
                "RPG::CommonEvent",
                {
                    "@id": ce_id,
                    "@name": name,
                    "@trigger": trigger,
                    "@switch_id": switch_id,
                    "@list": [],
                },
            )
        )
    return dump_marshal(arr)


def _make_save_bytes(
    *,
    map_id: int = 1,
    player_x: int = 5,
    player_y: int = 6,
    switches: list[object] | None = None,
    zoom_mode: bool | None = None,
    bloat_actor_payload: str = "",
) -> bytes:
    header = {
        RubySymbol("playtime_s"): "01:23:45",
        RubySymbol("frame_count"): 50000,
    }
    gmap_ivars: dict[str, object] = {"@map_id": map_id}
    if zoom_mode is not None:
        gmap_ivars["@zoom_mode"] = zoom_mode

    actors_data: list[object] = [
        None,
        RubyObject(
            "Game_Actor",
            {
                "@actor_id": 1,
                "@name": "Hero",
                "@level": 12,
                "@note_cache": bloat_actor_payload,
            },
        ),
    ]
    contents = {
        RubySymbol("system"): RubyObject("Game_System", {"@version_id": 1}),
        RubySymbol("switches"): RubyObject(
            "Game_Switches",
            {"@data": switches if switches is not None else [None, False, False]},
        ),
        RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None, 0]}),
        RubySymbol("self_switches"): RubyObject("Game_SelfSwitches", {"@data": {}}),
        RubySymbol("actors"): RubyObject("Game_Actors", {"@data": actors_data}),
        RubySymbol("party"): RubyObject("Game_Party", {"@gold": 500, "@actors": [1]}),
        RubySymbol("map"): RubyObject("Game_Map", gmap_ivars),
        RubySymbol("player"): RubyObject("Game_Player", {"@x": player_x, "@y": player_y}),
    }
    return dump_marshal_chunks([header, contents])


def _create_dir_link_or_junction(target: Path, link_path: Path) -> bool:
    if os.name == "nt":
        try:
            import _winapi  # type: ignore[import-not-found]

            _winapi.CreateJunction(str(target), str(link_path))
            return True
        except (ImportError, OSError):
            pass
    try:
        os.symlink(str(target), str(link_path), target_is_directory=True)
        return True
    except OSError:
        return False


def _create_minimal_vxace_dir(root: Path, *, laa_enabled: bool = True) -> None:
    (root / "Data").mkdir(parents=True, exist_ok=True)
    (root / "Save").mkdir(parents=True, exist_ok=True)
    (root / "Data" / "System.rvdata2").write_bytes(
        dump_marshal(RubyObject("RPG::System", {"@game_title": "Doctor Test"}))
    )
    (root / "Data" / "Tilesets.rvdata2").write_bytes(_make_tilesets_bytes())
    (root / "Data" / "Map001.rvdata2").write_bytes(_make_map_bytes())
    (root / "Data" / "CommonEvents.rvdata2").write_bytes(
        _make_common_events_bytes([(1, "NormalCE", 0, 0)])
    )
    (root / "Save" / "Save01.rvdata2").write_bytes(_make_save_bytes())
    chars = 0x0122 if laa_enabled else 0x0102
    (root / "Game.exe").write_bytes(_build_synthetic_pe(characteristics=chars))


class TestCleanRoomIsolation(unittest.TestCase):
    def test_zero_jizaihou_and_zero_ctypes_clean_room(self) -> None:
        src = (REPO_ROOT / "jizai_rpg" / "vxace_doctor.py").read_text(encoding="utf-8")
        self.assertNotIn("import jizaihou", src)
        self.assertNotIn("from jizaihou", src)
        self.assertNotIn("import ctypes", src)
        self.assertNotIn("from ctypes", src)
        self.assertNotIn("C:\\Users\\", src)

        script = r"""
import sys
sys.modules["jizaihou"] = None
sys.modules["ctypes"] = None

from jizai_rpg.vxace_doctor import (
    VxAceDoctorError,
    inspect_pe_laa,
    parse_errors_log,
    diagnose_save_and_map,
    diagnose_live_process,
    run_vxace_doctor,
)
res = diagnose_live_process(process_probe=lambda **kw: None)
assert res == {"running": False}
print("OK_DOCTOR_CLEANROOM")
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
        self.assertIn("OK_DOCTOR_CLEANROOM", proc.stdout)
        self.assertNotIn("ResourceWarning", proc.stderr)


class TestInspectPeLaa(unittest.TestCase):
    def test_pe32_laa_off_on_and_pe64(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            exe_off = base / "Game_off.exe"
            exe_on = base / "Game_on.exe"
            exe_64 = base / "Game_64.exe"
            exe_bad = base / "NotPE.exe"

            exe_off.write_bytes(_build_synthetic_pe(machine=0x014C, characteristics=0x0102, opt_magic=0x010B))
            exe_on.write_bytes(_build_synthetic_pe(machine=0x014C, characteristics=0x0122, opt_magic=0x010B))
            exe_64.write_bytes(_build_synthetic_pe(machine=0x8664, characteristics=0x0022, opt_magic=0x020B))
            exe_bad.write_bytes(b"NOT_AN_EXECUTABLE_HEADER" * 4)

            r_off = inspect_pe_laa(exe_off)
            self.assertTrue(r_off["valid_pe"])
            self.assertTrue(r_off["is_32bit"])
            self.assertFalse(r_off["laa_enabled"])
            self.assertEqual(r_off["va_limit_gb"], 2)
            self.assertTrue(r_off["needs_laa_patch"])
            self.assertEqual(r_off["characteristics_hex"], "0x0102")

            r_on = inspect_pe_laa(exe_on)
            self.assertTrue(r_on["valid_pe"])
            self.assertTrue(r_on["is_32bit"])
            self.assertTrue(r_on["laa_enabled"])
            self.assertEqual(r_on["va_limit_gb"], 4)
            self.assertFalse(r_on["needs_laa_patch"])

            r_64 = inspect_pe_laa(exe_64)
            self.assertFalse(r_64["is_32bit"])
            self.assertEqual(r_64["pe_format"], "PE32+")
            self.assertFalse(r_64["needs_laa_patch"])

            with self.assertRaises(VxAceDoctorError) as ctx_bad:
                inspect_pe_laa(exe_bad)
            self.assertEqual(ctx_bad.exception.code, "invalid_pe")

            # e_lfanew 越界拦截
            bad_off = bytearray(128)
            bad_off[0:2] = b"MZ"
            struct.pack_into("<I", bad_off, 0x3C, 0xFFFF)
            exe_oob = base / "OOB.exe"
            exe_oob.write_bytes(bytes(bad_off))
            with self.assertRaises(VxAceDoctorError) as ctx_oob:
                inspect_pe_laa(exe_oob)
            self.assertEqual(ctx_oob.exception.code, "invalid_pe")

            # 超大文件上限保护
            orig_lstat = Path.lstat
            fake_stat_res = os.stat_result((0o100644, 0, 0, 1, 0, 0, 300 * 1024 * 1024, 0, 0, 0))

            def fake_lstat(self_path: Path) -> os.stat_result:
                if self_path.name == "Game_on.exe":
                    return fake_stat_res
                return orig_lstat(self_path)

            with patch.object(Path, "lstat", fake_lstat):
                with self.assertRaises(VxAceDoctorError) as ctx_big:
                    inspect_pe_laa(exe_on)
            self.assertEqual(ctx_big.exception.code, "file_too_large")

    def test_pe_rejects_unc_device_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            exe = base / "Game.exe"
            exe.write_bytes(_build_synthetic_pe())

            for bad in (
                r"\\127.0.0.1\share\Game.exe",
                "//server/share/Game.exe",
                r"\\.\PhysicalDrive0",
                r"\\?\C:\Windows\notepad.exe",
                "",
                "bad\x00.exe",
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(VxAceDoctorError):
                        inspect_pe_laa(bad)

            # 文件本身 symlink 拦截
            orig_is_symlink = Path.is_symlink

            def fake_sym(self_path: Path) -> bool:
                if self_path.name == "Game.exe":
                    return True
                return orig_is_symlink(self_path)

            with patch.object(Path, "is_symlink", fake_sym):
                with self.assertRaises(VxAceDoctorError) as ctx:
                    inspect_pe_laa(exe)
            self.assertEqual(ctx.exception.code, "symlink_not_allowed")

            # 父目录为真实 junction 拦截
            link_dir = base / "linked_parent"
            if _create_dir_link_or_junction(base, link_dir):
                try:
                    with self.assertRaises(VxAceDoctorError) as ctx_j:
                        inspect_pe_laa(link_dir / "Game.exe")
                    self.assertEqual(ctx_j.exception.code, "symlink_not_allowed")
                finally:
                    os.rmdir(link_dir) if os.name == "nt" else os.unlink(link_dir)


class TestParseErrorsLog(unittest.TestCase):
    def test_missing_and_utf8_multiple_exceptions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            res_empty = parse_errors_log(game)
            self.assertFalse(res_empty["exists"])
            self.assertEqual(res_empty["entries"], [])
            self.assertIsNone(res_empty["latest"])

            log_content = "\n".join(
                [
                    "2026-12-20 10:00:00",
                    "Script 'Game_Interpreter' line 1411: NoMethodError occurred.",
                    "undefined method `[]' for nil:NilClass",
                    "Backtrace:",
                    "  from {0088}:1411:in `command_122'",
                    "  from {0088}:200:in `execute_command'",
                    "----------------------------------------",
                    "2026-12-21 11:30:00",
                    "FiberError: dead fiber called",
                    "  from Game_Interpreter:112:in `resume'",
                    "  from Game_Map:890:in `update_interpreter'",
                    "----------------------------------------",
                    "2026-12-24 20:15:30",
                    "Script 'Sprite_Character' line 82: RGSSError occurred.",
                    "disposed bitmap",
                    "  from Sprite_Character:82:in `update_bitmap'",
                    "  from Spriteset_Map:145:in `update_characters'",
                ]
            )
            (game / "errors.txt").write_text(log_content, encoding="utf-8")

            parsed = parse_errors_log(game, max_entries=5)
            self.assertTrue(parsed["exists"])
            self.assertEqual(parsed["encoding"], "utf-8-sig")
            self.assertEqual(parsed["total_entries"], 3)
            self.assertEqual(len(parsed["entries"]), 3)

            # 按最近优先排序
            latest = parsed["latest"]
            self.assertEqual(latest["timestamp"], "2026-12-24 20:15:30")
            self.assertEqual(latest["exception_class"], "RGSSError")
            self.assertEqual(latest["cause_code"], "rgss_disposed_resource")
            self.assertIn("Sprite_Character", latest["script_location"])
            self.assertGreaterEqual(len(latest["backtrace"]), 2)

            second = parsed["entries"][1]
            self.assertEqual(second["exception_class"], "FiberError")
            self.assertEqual(second["cause_code"], "fiber_error")

            third = parsed["entries"][2]
            self.assertEqual(third["exception_class"], "NoMethodError")
            self.assertEqual(third["cause_code"], "no_method_on_nil")

            # max_entries 限流与非法参数校验
            top1 = parse_errors_log(game, max_entries=1)
            self.assertEqual(len(top1["entries"]), 1)
            self.assertEqual(top1["entries"][0]["exception_class"], "RGSSError")

            for bad_max in (0, -1, True, 101, "5"):
                with self.assertRaises(VxAceDoctorError) as ctx_m:
                    parse_errors_log(game, max_entries=bad_max)  # type: ignore[arg-type]
                self.assertEqual(ctx_m.exception.code, "invalid_argument")

    def test_cp932_and_gbk_encoding_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            g_jp = base / "jp_game"
            g_jp.mkdir()
            jp_text = (
                "2026/12/24 12:00:00\n"
                "Script 'キャッシュ管理' line 42: RGSSError occurred.\n"
                "failed to create bitmap (ビットマップの作成に失敗しました)\n"
            )
            (g_jp / "errors.txt").write_bytes(jp_text.encode("cp932"))
            res_jp = parse_errors_log(g_jp)
            self.assertEqual(res_jp["encoding"], "cp932")
            self.assertEqual(res_jp["latest"]["cause_code"], "memory_or_bitmap_exhausted")
            self.assertIn("キャッシュ管理", res_jp["latest"]["script_location"])

            g_cn = base / "cn_game"
            g_cn.mkdir()
            cn_text = (
                "2026-12-24 13:00:00\n"
                "Script '立绘管理模块' line 99: NoMethodError occurred.\n"
                "undefined method `width' for nil:NilClass 无法读取图像数据\n"
            )
            (g_cn / "errors.txt").write_bytes(cn_text.encode("gbk"))
            res_cn = parse_errors_log(g_cn)
            self.assertIn(res_cn["encoding"], ("gb18030", "gbk"))
            self.assertEqual(res_cn["latest"]["cause_code"], "no_method_on_nil")
            self.assertIn("无法读取图像数据", res_cn["latest"]["message"])


class TestDiagnoseSaveMapAndLive(unittest.TestCase):
    def test_dense_map_parallel_events_zoom_and_save_bloat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            _create_minimal_vxace_dir(game, laa_enabled=False)

            # 构造高密地图：95 个事件（90 种不同 character_name，20 个 trigger==4 并行事件）
            events: dict[int, RubyObject] = {}
            for eid in range(1, 96):
                trig = 4 if eid <= 20 else 0
                cname = f"ActorSheet_{eid:03d}" if eid <= 90 else ""
                events[eid] = _make_map_event(eid, trigger=trig, character_name=cname)
            (game / "Data" / "Map001.rvdata2").write_bytes(
                _make_map_bytes(width=120, height=100, events=events, display_name="Crowded City")
            )

            # 构造 10 个激活的并行公共事件（trigger==2 且对应开关开启）+ 2 个未开启的
            ce_specs = [(i, f"ParallelCE_{i}", 2, i) for i in range(1, 13)]
            (game / "Data" / "CommonEvents.rvdata2").write_bytes(_make_common_events_bytes(ce_specs))

            switches: list[object] = [None] + [True] * 10 + [False, False]
            # 膨胀 actors 节点
            bloat_str = "X" * (2 * 1024 * 1024 + 4096)
            (game / "Save" / "Save01.rvdata2").write_bytes(
                _make_save_bytes(
                    map_id=1,
                    switches=switches,
                    zoom_mode=True,
                    bloat_actor_payload=bloat_str,
                )
            )

            diag = diagnose_save_and_map(game)
            self.assertTrue(diag["has_save"])
            self.assertEqual(diag["save_name"], "Save01.rvdata2")
            self.assertEqual(diag["map_id"], 1)
            self.assertEqual(diag["map_width"], 120)
            self.assertEqual(diag["map_height"], 100)
            self.assertEqual(diag["active_events"], 95)
            self.assertEqual(diag["parallel_events"], 20)
            self.assertEqual(diag["unique_character_names"], 90)
            self.assertEqual(diag["active_parallel_common_events"], 10)
            self.assertTrue(diag["zoom_mode"])
            self.assertEqual(diag["top_bloat_keys"][0]["key"], "actors")
            self.assertGreater(diag["top_bloat_keys"][0]["byte_ratio"], 0.90)

            # 结合 mock 活进程 + errors.txt 走完整 run_vxace_doctor
            (game / "errors.txt").write_text(
                "2026-12-24 20:00:00\nScript 'Scene_Map' line 50: RGSSError occurred.\nfailed to create bitmap\n",
                encoding="utf-8",
            )

            def fake_probe(*, pid=None, game_dir=None):
                del pid, game_dir
                return {
                    "pid": 12345,
                    "name": "Game.exe",
                    "exe_path": str(game / "Game.exe"),
                    "private_bytes": int(1.85 * 1024 * 1024 * 1024),
                    "virtual_bytes": int(1.92 * 1024 * 1024 * 1024),
                    "working_set_bytes": int(1.60 * 1024 * 1024 * 1024),
                    "gdi_handles": 6200,
                    "user_handles": 5400,
                    "handle_count": 900,
                    "modules": [
                        r"C:\Windows\SysWOW64\kernel32.dll",
                        str(game / "System" / "RGSS301.dll"),
                        r"D:\Tools\MTool\RGSSHook.dll",
                        r"C:\Program Files\Huorong\Sysdiag\hrhook.dll",
                        r"C:\Program Files (x86)\Steam\GameOverlayRenderer.dll",
                    ],
                }

            report = run_vxace_doctor(game, include_live=True, process_probe=fake_probe)
            self.assertTrue(report["ok"])
            self.assertEqual(report["summary_level"], "critical")

            codes = {f["code"] for f in report["findings"]}
            self.assertIn("pe_laa_disabled", codes)
            self.assertIn("save_top_key_bloat", codes)
            self.assertIn("map_character_bitmap_warn", codes)
            self.assertIn("map_parallel_events_warn", codes)
            self.assertIn("parallel_common_events_warn", codes)
            self.assertIn("map_zoom_mode_enabled", codes)
            self.assertIn("errors_log_memory_or_bitmap_exhausted", codes)
            self.assertIn("live_memory_critical", codes)
            self.assertIn("live_gdi_handles_leak", codes)
            self.assertIn("live_user_handles_leak", codes)
            self.assertIn("live_injected_dlls", codes)

            # 校验非系统 DLL 分类与白名单过滤（kernel32.dll 和 RGSS301.dll 被过滤）
            non_sys = report["live"]["non_system_dlls"]
            dll_cats = {d["name"]: d["category"] for d in non_sys}
            self.assertNotIn("kernel32.dll", dll_cats)
            self.assertNotIn("RGSS301.dll", dll_cats)
            self.assertEqual(dll_cats["RGSSHook.dll"], "rgss_hook")
            self.assertEqual(dll_cats["hrhook.dll"], "antivirus_hook")
            self.assertEqual(dll_cats["GameOverlayRenderer.dll"], "overlay")

    def test_healthy_game_and_no_live_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            _create_minimal_vxace_dir(game, laa_enabled=True)

            report = run_vxace_doctor(game, include_live=True, process_probe=lambda **kw: [])
            self.assertTrue(report["ok"])
            self.assertEqual(report["summary_level"], "ok")
            self.assertEqual(report["findings"], [])
            self.assertEqual(report["live"], {"running": False})

            report_skip = run_vxace_doctor(game, include_live=False)
            self.assertEqual(report_skip["summary_level"], "ok")
            self.assertEqual(report_skip["live"], {"running": False, "skipped": True})

    def test_real_world_zoom_100_star_error_and_large_common_events_fast_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            _create_minimal_vxace_dir(game, laa_enabled=True)
            # 1. zoom_mode=100（100% 原比例）绝不误报开启缩放
            (game / "Save" / "Save01.rvdata2").write_bytes(
                _make_save_bytes(map_id=1, zoom_mode=100)
            )
            # 2. 超大 CommonEvents.rvdata2 (>16 MiB) 优雅快路径跳过，不报错崩溃
            (game / "Data" / "CommonEvents.rvdata2").write_bytes(b"\x00" * (16 * 1024 * 1024 + 128))
            # 3. *Error + Exception : + JSON array trace: 格式多条分段解析
            (game / "errors.txt").write_text(
                "*Error - v3.06.00 - 2026-12-19 17:13:12 (Saturday)\n"
                "Exception : FiberError\n"
                "fiber called across stack rewinding barrier\n"
                "trace:\n"
                '["( Game_Interpreter ):118:in `resume\'"]\n'
                "*Error - v3.06.00 - 2026-12-24 03:47:50 (Thursday)\n"
                "Exception : NoMethodError\n"
                "undefined method `disposed?' for #<Viewport:0x48586ba8>\n"
                "trace:\n"
                '["Patch/MemClean.rb:405:in `ui_dispose\'", "( Scene_Base ):14:in `main\'"]\n',
                encoding="utf-8",
            )

            report = run_vxace_doctor(game, include_live=False)
            self.assertTrue(report["ok"])
            self.assertFalse(report["save_map"]["zoom_mode"])
            self.assertEqual(report["save_map"]["common_events"]["skipped_reason"], "large_file_fast_skip")
            self.assertEqual(report["errors_log"]["total_entries"], 2)
            self.assertEqual(report["errors_log"]["latest"]["exception_class"], "NoMethodError")
            self.assertEqual(report["errors_log"]["latest"]["timestamp"], "2026-12-24 03:47:50")
            self.assertEqual(report["errors_log"]["latest"]["script_location"], "Patch/MemClean.rb:405:in `ui_dispose'")
            self.assertNotIn("map_zoom_mode_enabled", {f["code"] for f in report["findings"]})

    def test_mtool_junction_readonly_compat_and_unsafe_symlink_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_game = base / "real_game"
            _create_minimal_vxace_dir(real_game, laa_enabled=True)

            # 1. UNC / 设备路径全入口拒绝
            for bad in (
                r"\\127.0.0.1\share\game",
                "//server/share/game",
                r"\\.\PhysicalDrive0",
                r"\\?\C:\Windows",
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(VxAceDoctorError) as c1:
                        parse_errors_log(bad)
                    self.assertEqual(c1.exception.code, "unsafe_path")
                    with self.assertRaises(VxAceDoctorError) as c2:
                        diagnose_save_and_map(bad)
                    self.assertEqual(c2.exception.code, "unsafe_path")
                    with self.assertRaises(VxAceDoctorError) as c3:
                        run_vxace_doctor(bad, include_live=False)
                    self.assertEqual(c3.exception.code, "unsafe_path")

            # 2. 非 VX Ace 目录的非法 junction 必须拒绝
            plain_outside = base / "plain_outside"
            plain_outside.mkdir()
            (plain_outside / "errors.txt").write_text("NoMethodError: test\n", encoding="utf-8")
            bad_link = base / "bad_link"
            if _create_dir_link_or_junction(plain_outside, bad_link):
                try:
                    with self.assertRaises(VxAceDoctorError) as ctx_bad_j:
                        parse_errors_log(bad_link)
                    self.assertEqual(ctx_bad_j.exception.code, "symlink_not_allowed")
                finally:
                    os.rmdir(bad_link) if os.name == "nt" else os.unlink(bad_link)

            # 3. 合法 MTool 联接包装（Data/ 为 junction 指向真实 VX Ace 目录）只读兼容
            mtool_wrapper = base / "mtool_wrapper"
            mtool_wrapper.mkdir()
            if _create_dir_link_or_junction(real_game / "Data", mtool_wrapper / "Data"):
                try:
                    rep = run_vxace_doctor(mtool_wrapper, include_live=False)
                    self.assertTrue(rep["ok"])
                    self.assertTrue(rep["via_symlink_wrapper"])
                    self.assertEqual(Path(rep["game_dir"]), real_game.resolve())
                    self.assertEqual(rep["summary_level"], "ok")
                finally:
                    link_d = mtool_wrapper / "Data"
                    os.rmdir(link_d) if os.name == "nt" else os.unlink(link_d)

            # 4. 非法 pid / include_live / save_name 拦截
            with self.assertRaises(VxAceDoctorError):
                diagnose_live_process(pid=True)  # type: ignore[arg-type]
            with self.assertRaises(VxAceDoctorError):
                diagnose_live_process(pid=0)
            with self.assertRaises(VxAceDoctorError):
                run_vxace_doctor(real_game, include_live=1)  # type: ignore[arg-type]
            with self.assertRaises(VxAceDoctorError):
                diagnose_save_and_map(real_game, save_name="../Save01.rvdata2")

            # 5. errors.txt / Save01.rvdata2 / CommonEvents.rvdata2 为 symlink 时严格拒绝
            (real_game / "errors.txt").write_text("FiberError: dead fiber\n", encoding="utf-8")
            orig_is_symlink = Path.is_symlink

            for target_name, call_fn in (
                ("errors.txt", lambda: parse_errors_log(real_game)),
                ("Save01.rvdata2", lambda: diagnose_save_and_map(real_game, save_name="Save01.rvdata2")),
                ("CommonEvents.rvdata2", lambda: diagnose_save_and_map(real_game)),
            ):
                with self.subTest(symlink_file=target_name):
                    def fake_file_sym(self_path: Path, _t: str = target_name) -> bool:
                        if self_path.name == _t:
                            return True
                        return orig_is_symlink(self_path)

                    with patch.object(Path, "is_symlink", fake_file_sym):
                        with self.assertRaises(VxAceDoctorError) as ctx_fs:
                            call_fn()
                    self.assertEqual(ctx_fs.exception.code, "symlink_not_allowed")

    def test_live_laa_threshold_matching_and_root_or_no_save_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve(strict=True)
            game = base / "game_root_layout"
            game.mkdir()
            # 无 Data/ 仅加密包 + 根目录存档（带运行态 Game_Map.@events）+ 损坏 Game.exe
            (game / "Game.rgss3a").write_bytes(b"RGSSAD\x00\x03mock")
            (game / "Game.exe").write_bytes(b"BROKEN_EXE_NOT_PE" * 6)
            header = {RubySymbol("playtime_s"): "00:05:00", RubySymbol("frame_count"): 18000}
            rt_ev = RubyObject(
                "Game_Event",
                {"@id": 1, "@erased": False, "@trigger": 4, "@character_name": "HeroWalk"},
            )
            rt_erased = RubyObject(
                "Game_Event",
                {"@id": 2, "@erased": True, "@trigger": 4, "@character_name": "ErasedWalk"},
            )
            contents = {
                RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 3, "@events": {1: rt_ev, 2: rt_erased}}),
                RubySymbol("player"): RubyObject("Game_Player", {"@x": 2, "@y": 4}),
                RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None]}),
            }
            (game / "Save01.rvdata2").write_bytes(dump_marshal_chunks([header, contents]))

            sm = diagnose_save_and_map(game, save_name="Save01.rvdata2")
            self.assertTrue(sm["has_save"])
            self.assertEqual(sm["map_id"], 3)
            self.assertTrue(sm["map"].get("runtime_fallback"))
            self.assertEqual(sm["active_events"], 1)
            self.assertEqual(sm["parallel_events"], 1)
            self.assertEqual(sm["unique_character_names"], 1)

            rep_bad_exe = run_vxace_doctor(game, include_live=False)
            self.assertEqual(rep_bad_exe["summary_level"], "warn")
            self.assertIn("invalid_game_exe_pe", {f["code"] for f in rep_bad_exe["findings"]})

            # 无存档目录优雅返回 has_save=False
            empty_game = base / "empty_vxace"
            (empty_game / "Data").mkdir(parents=True)
            (empty_game / "Data" / "System.rvdata2").write_bytes(
                dump_marshal(RubyObject("RPG::System", {"@game_title": "NoSave"}))
            )
            sm_empty = diagnose_save_and_map(empty_game)
            self.assertFalse(sm_empty["has_save"])
            self.assertEqual(sm_empty["save_size_bytes"], 0)

            # 多进程按 game_dir / pid 精确匹配 + 4GB LAA vs 2GB 阈值差异
            other_dir = base / "other_game"
            other_dir.mkdir()
            procs = [
                {
                    "pid": 1001,
                    "name": "Game.exe",
                    "exe_path": str(other_dir / "Game.exe"),
                    "virtual_bytes": int(1.85 * 1024 * 1024 * 1024),
                    "laa_enabled": False,
                },
                {
                    "pid": 2002,
                    "name": "Game.exe",
                    "exe_path": str(empty_game / "Game.exe"),
                    "virtual_bytes": int(1.85 * 1024 * 1024 * 1024),
                    "laa_enabled": True,
                },
            ]
            # 匹配 empty_game -> pid=2002（开 4GB LAA，1.85GB 仅 ~46% 无告警）
            live_laa_on = diagnose_live_process(game_dir=empty_game, process_probe=lambda **kw: procs)
            self.assertTrue(live_laa_on["running"])
            self.assertEqual(live_laa_on["pid"], 2002)
            self.assertEqual(live_laa_on["va_limit_gb"], 4)
            self.assertEqual(live_laa_on["alerts"], [])

            # 按 pid=1001 精确匹配（未开 LAA，1.85GB/2GB = 92.5% -> memory_critical）
            live_laa_off = diagnose_live_process(pid=1001, process_probe=lambda **kw: procs)
            self.assertTrue(live_laa_off["running"])
            self.assertEqual(live_laa_off["pid"], 1001)
            self.assertIn("memory_critical", live_laa_off["alerts"])

            # 无匹配 pid 返回 running=False
            live_miss = diagnose_live_process(pid=9999, process_probe=lambda **kw: procs)
            self.assertEqual(live_miss, {"running": False})


if __name__ == "__main__":
    unittest.main()
