"""洁净室离线单元测试：VX Ace（32-bit RGSS3）只读实时内存探针（`vxace_live`）。

全部测试均在 `jizaihou.backends.win32_memory.MockProcessMemoryBackend` 与
`tempfile.TemporaryDirectory()` 上离线合成 32 位 Ruby 1.9.2 内存镜像与 `.rvdata2` 文件：
- 零真实进程访问、零真实游戏目录触碰、零内存写入、零 `ResourceWarning`；
- 覆盖 `find_vxace_processes`、`derive_ivar_layout`、`read_live_map`（`RFloat` + Fixnum + 运行态扩容）、
  `read_live_player`（路径 A 嵌入/堆 `RString`、路径 B `RObject` 扫描、路径 C 视野估算）、
  `read_live_party`、`get_overview(include_route=True)`、自定义偏移存档校准、外部槽位生命周期与错误边界。
"""

from __future__ import annotations

import ast
import builtins
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from jizaihou.backends.win32_memory import MockProcessMemoryBackend, ProcessInfo
from jizaihou.state.native_slot import NativeProcessSlot

from jizai_rpg.marshal48 import MarshalWriter, RubyObject, RubyUserDef, dump_marshal, dump_marshal_chunks
import jizai_rpg.vxace_live as vxace_live_mod
from jizai_rpg.vxace_live import (
    DEFAULT_GAME_MAP_IVARS,
    DEFAULT_GAME_MAP_NUMIV,
    DEFAULT_GAME_PARTY_IVARS,
    DEFAULT_GAME_PARTY_NUMIV,
    DEFAULT_GAME_PLAYER_IVARS,
    DEFAULT_GAME_PLAYER_NUMIV,
    VxAceLiveError,
    VxAceLiveProbe,
    derive_ivar_layout,
    find_vxace_processes,
)

_QFALSE = 0
_QTRUE = 2
_QNIL = 4


def _fixnum(value: int) -> int:
    """编码 32 位 Ruby 1.9.2 Fixnum（有符号 31 位整数左移 1 位加 tag 1）。"""
    return ((value << 1) | 1) & 0xFFFFFFFF


class _Ruby32HeapBuilder:
    """在单一连续字节缓冲中按 32 位 Ruby 1.9.2 (RGSS3) 布局手工构造内存镜像。"""

    def __init__(self, base_address: int = 0x2000_0000, size: int = 65536) -> None:
        self.base = base_address
        self.buf = bytearray(size)
        self._cursor = 0x100  # 留出头部留白，避免偏移 0 碰撞

    def _alloc(self, nbytes: int, align: int = 4) -> int:
        rem = self._cursor % align
        if rem:
            self._cursor += align - rem
        off = self._cursor
        if off + nbytes > len(self.buf):
            raise RuntimeError("Mock Ruby heap exhausted")
        self._cursor += nbytes
        return self.base + off

    def _put(self, addr: int, data: bytes) -> None:
        off = addr - self.base
        self.buf[off : off + len(data)] = data

    def alloc_rbasic(self, flags: int, klass: int = 0) -> int:
        addr = self._alloc(20, align=4)
        self._put(addr, struct.pack("<II", flags & 0xFFFFFFFF, klass & 0xFFFFFFFF))
        return addr

    def alloc_rclass(self) -> int:
        return self.alloc_rbasic(0x02, 0)

    def alloc_rhash(self, klass: int) -> int:
        return self.alloc_rbasic(0x08, klass)

    def alloc_rarray(self, klass: int) -> int:
        return self.alloc_rbasic(0x07, klass)

    def alloc_rfloat(self, klass: int, value: float, *, flags: int = 0x04) -> int:
        addr = self._alloc(16, align=8)
        self._put(addr, struct.pack("<IId", flags & 0xFFFFFFFF, klass & 0xFFFFFFFF, float(value)))
        return addr

    def alloc_embedded_rstring(self, klass: int, text: str) -> int:
        raw = text.encode("utf-8")
        if len(raw) > 11:
            raise ValueError("Embedded RString on 32-bit Ruby 1.9.2 fits at most 11 bytes")
        flags = 0x05 | ((len(raw) & 0x1F) << 14)
        addr = self._alloc(20, align=4)
        payload = struct.pack("<II", flags, klass & 0xFFFFFFFF) + raw + b"\x00"
        self._put(addr, payload)
        return addr

    def alloc_heap_rstring(self, klass: int, text: str) -> tuple[int, int]:
        raw = text.encode("utf-8")
        buf_addr = self._alloc(len(raw) + 4, align=4)
        self._put(buf_addr, raw + b"\x00")
        rstr_addr = self._alloc(20, align=4)
        flags = 0x2005  # T_STRING | RSTRING_NOEMBED
        self._put(
            rstr_addr,
            struct.pack("<IIIII", flags, klass & 0xFFFFFFFF, len(raw), buf_addr, len(raw)),
        )
        return rstr_addr, buf_addr

    def alloc_ivptr(self, slots: list[int]) -> int:
        addr = self._alloc(max(4, len(slots) * 4), align=4)
        if slots:
            self._put(addr, struct.pack(f"<{len(slots)}I", *(v & 0xFFFFFFFF for v in slots)))
        return addr

    def alloc_robject(
        self,
        klass: int,
        ivars: list[int],
        *,
        flags: int = 0x01,
        numiv_override: int | None = None,
    ) -> tuple[int, int]:
        ivptr = self.alloc_ivptr(ivars)
        obj_addr = self._alloc(20, align=4)
        numiv = len(ivars) if numiv_override is None else numiv_override
        self._put(
            obj_addr,
            struct.pack("<IIIII", flags & 0xFFFFFFFF, klass & 0xFFFFFFFF, numiv, ivptr, 0),
        )
        return obj_addr, ivptr

    def register(
        self,
        backend: MockProcessMemoryBackend,
        pid: int,
        *,
        writable: bool = True,
    ) -> None:
        backend.add_region(pid, self.base, bytes(self.buf), writable=writable)


# ---------------------------------------------------------------------------
# 离线 .rvdata2 夹具构造辅助
# ---------------------------------------------------------------------------


def _pack_table_1d(values: list[int]) -> RubyUserDef:
    n = len(values)
    header = struct.pack("<5I", 1, n, 1, 1, n)
    body = struct.pack(f"<{n}H", *(v & 0xFFFF for v in values)) if n else b""
    return RubyUserDef("Table", header + body)


def _pack_table_3d(
    width: int,
    height: int,
    zsize: int,
    layers: dict[tuple[int, int, int], int],
    *,
    default_z0: int = 1,
) -> RubyUserDef:
    total = width * height * zsize
    arr = [0] * total
    if default_z0 != 0 and zsize >= 1:
        for y in range(height):
            for x in range(width):
                arr[x + y * width] = default_z0
    for (x, y, z), tid in layers.items():
        arr[x + y * width + z * width * height] = tid
    header = struct.pack("<5I", 3, width, height, zsize, total)
    body = struct.pack(f"<{total}h", *arr) if total else b""
    return RubyUserDef("Table", header + body)


def _write_test_map_data(game_dir: Path) -> None:
    """在临时目录生成最小可用的 MapInfos / Tilesets / Map001.rvdata2。"""
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Tilesets: 1=可通地面(0x00), 2=阻挡墙(0x0F)
    flags = [0x00, 0x00, 0x0F] + [0x00] * 13
    tilesets = [
        None,
        RubyObject("RPG::Tileset", {"@id": 1, "@name": "基础图块", "@flags": _pack_table_1d(flags)}),
    ]
    w = MarshalWriter()
    w.write_object(tilesets)
    (data_dir / "Tilesets.rvdata2").write_bytes(w.to_bytes())

    # MapInfos: Map 1 & Map 2
    map_infos = {
        1: RubyObject("RPG::MapInfo", {"@name": "试炼大厅", "@parent_id": 0, "@order": 1}),
        2: RubyObject("RPG::MapInfo", {"@name": "王座回廊", "@parent_id": 1, "@order": 2}),
    }
    (data_dir / "MapInfos.rvdata2").write_bytes(dump_marshal(map_infos))

    # Map001: 6x4 房间，(2,1) 放一堵墙，(4,1) 放通往 Map 2 的传送门事件
    transfer_cmd = RubyObject(
        "RPG::EventCommand",
        {"@code": 201, "@indent": 0, "@parameters": [0, 2, 3, 4, 8]},
    )
    end_cmd = RubyObject("RPG::EventCommand", {"@code": 0, "@indent": 0, "@parameters": []})
    page = RubyObject(
        "RPG::Event::Page",
        {
            "@condition": RubyObject("RPG::Event::Page::Condition", {}),
            "@graphic": RubyObject(
                "RPG::Event::Page::Graphic",
                {"@tile_id": 0, "@character_name": "", "@character_index": 0, "@direction": 2, "@pattern": 1},
            ),
            "@priority_type": 0,
            "@trigger": 1,
            "@through": False,
            "@list": [transfer_cmd, end_cmd],
        },
    )
    portal_ev = RubyObject(
        "RPG::Event",
        {"@id": 1, "@name": "前往王座", "@x": 4, "@y": 1, "@pages": [page]},
    )
    map_obj = RubyObject(
        "RPG::Map",
        {
            "@display_name": "试炼大厅一层",
            "@tileset_id": 1,
            "@width": 6,
            "@height": 4,
            "@scroll_type": 0,
            "@data": _pack_table_3d(6, 4, 4, {(2, 1, 0): 2}, default_z0=1),
            "@events": {1: portal_ev},
        },
    )
    (data_dir / "Map001.rvdata2").write_bytes(dump_marshal(map_obj))


def _write_test_save(
    save_path: Path,
    *,
    map_ivars: dict[str, object] | None = None,
    player_ivars: dict[str, object] | None = None,
    party_ivars: dict[str, object] | None = None,
) -> None:
    """合成标准双 chunk VX Ace 存档（header + contents）。"""
    save_path.parent.mkdir(parents=True, exist_ok=True)
    if map_ivars is None:
        map_ivars = {
            "@screen": None,
            "@interpreter": None,
            "@map_id": 1,
            "@events": {},
            "@display_x": 0,
            "@display_y": 0,
            "@vehicles": [],
            "@parallax_name": "",
            "@map": None,
            "@tileset_id": 1,
        }
        for i in range(len(map_ivars), 28):
            map_ivars[f"@pad_{i}"] = 0

    if player_ivars is None:
        player_ivars = {
            "@id": 0,
            "@x": 1,
            "@y": 1,
            "@real_x": 1,
            "@real_y": 1,
            "@tile_id": 0,
            "@character_name": "Main01_cip",
            "@character_index": 0,
            "@move_speed": 4,
            "@move_frequency": 6,
            "@walk_anime": True,
            "@step_anime": False,
            "@direction_fix": False,
            "@opacity": 255,
            "@blend_type": 0,
            "@direction": 2,
        }
        for i in range(len(player_ivars), 45):
            player_ivars[f"@pad_{i}"] = 0

    if party_ivars is None:
        party_ivars = {
            "@in_battle": False,
            "@last_item": None,
            "@gold": 100,
            "@steps": 5,
            "@menu_actor_id": 1,
            "@target_actor_id": 1,
            "@actors": [1],
            "@items": {},
            "@weapons": {},
            "@armors": {},
        }
        for i in range(len(party_ivars), 12):
            party_ivars[f"@pad_{i}"] = 0

    header = {"playtime_s": "00:05:12", "frame_count": 18720}
    contents = {
        "map": RubyObject("Game_Map", map_ivars),
        "player": RubyObject("Game_Player", player_ivars),
        "party": RubyObject("Game_Party", party_ivars),
    }
    save_path.write_bytes(dump_marshal_chunks([header, contents]))


class TestVxAceLive(unittest.TestCase):
    """VX Ace 原生只读探针离线测试套件。"""

    def test_clean_room_no_ctypes_and_lazy_jizaihou_import(self) -> None:
        src_path = Path(vxace_live_mod.__file__).resolve()
        source = src_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(src_path))

        # 1. 全文件严禁导入 ctypes 或直接调用 Win32 内存 API
        forbidden_names = {"ctypes", "OpenProcess", "ReadProcessMemory", "VirtualQueryEx"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden_names)
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                self.assertNotIn(mod, forbidden_names)
                for alias in node.names:
                    self.assertNotIn(alias.name, forbidden_names)
            elif isinstance(node, ast.Attribute):
                self.assertNotIn(node.attr, forbidden_names)

        # 2. 模块顶层严禁硬导入 jizaihou
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    self.assertNotEqual(alias.name.split(".")[0], "jizaihou")
            elif isinstance(stmt, ast.ImportFrom):
                mod = (stmt.module or "").split(".")[0]
                self.assertNotEqual(mod, "jizaihou")

        # 3. 模拟缺失 jizaihou：derive_ivar_layout 照常工作，在线入口抛出清晰 VxAceLiveError
        real_import = builtins.__import__

        def _block_jizaihou(name: str, *args: object, **kwargs: object) -> object:
            if name == "jizaihou" or name.startswith("jizaihou."):
                raise ModuleNotFoundError("No module named 'jizaihou'")
            return real_import(name, *args, **kwargs)

        with patch.object(builtins, "__import__", side_effect=_block_jizaihou):
            layout = derive_ivar_layout(None)
            self.assertEqual(layout["source"], "default")

            with self.assertRaises(VxAceLiveError) as ctx_proc:
                find_vxace_processes()
            self.assertIn("jizaihou", str(ctx_proc.exception))

            with self.assertRaises(VxAceLiveError) as ctx_probe:
                VxAceLiveProbe(1234)
            self.assertIn("jizaihou", str(ctx_probe.exception))

    def test_find_vxace_processes_matching_and_errors(self) -> None:
        backend = MockProcessMemoryBackend(
            processes=[
                ProcessInfo(4200, "notepad.exe", r"C:\Windows\notepad.exe"),
                ProcessInfo(3010, "GAME.EXE", r"D:\RPG\Alpha\GAME.EXE"),
                ProcessInfo(1050, "Game.exe", r"D:\RPG\Beta\Game.exe"),
                ProcessInfo(5100, "custom_rgss.exe", r"D:\RPG\Custom\custom_rgss.exe"),
            ]
        )

        found = find_vxace_processes(backend=backend)
        self.assertEqual(
            found,
            [
                {"pid": 1050, "name": "Game.exe", "exe_path": r"D:\RPG\Beta\Game.exe"},
                {"pid": 3010, "name": "GAME.EXE", "exe_path": r"D:\RPG\Alpha\GAME.EXE"},
            ],
        )

        custom = find_vxace_processes(backend=backend, names=("custom_rgss.exe",))
        self.assertEqual([p["pid"] for p in custom], [5100])

        with self.assertRaises(ValueError):
            find_vxace_processes(backend=backend, names="game.exe")  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            find_vxace_processes(backend=backend, names=())

        class _BrokenBackend:
            def list_processes(self) -> list[object]:
                raise RuntimeError("snapshot error")

        with self.assertRaises(VxAceLiveError):
            find_vxace_processes(backend=_BrokenBackend())

    def test_derive_ivar_layout_defaults_corrupt_skip_and_newest_save(self) -> None:
        # None -> 标准 RGSS3 默认布局
        default_layout = derive_ivar_layout(None)
        self.assertEqual(default_layout["source"], "default")
        self.assertEqual(default_layout["game_map"]["ivars"], DEFAULT_GAME_MAP_IVARS)
        self.assertEqual(default_layout["game_map"]["numiv"], DEFAULT_GAME_MAP_NUMIV)
        self.assertEqual(default_layout["game_player"]["ivars"], DEFAULT_GAME_PLAYER_IVARS)
        self.assertEqual(default_layout["game_player"]["numiv"], DEFAULT_GAME_PLAYER_NUMIV)
        self.assertEqual(default_layout["game_party"]["ivars"], DEFAULT_GAME_PARTY_IVARS)
        self.assertEqual(default_layout["game_party"]["numiv"], DEFAULT_GAME_PARTY_NUMIV)

        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            # 无存档目录 -> 回退默认布局
            empty_layout = derive_ivar_layout(game_dir)
            self.assertEqual(empty_layout["source"], "default")
            self.assertIsNone(empty_layout["save_file"])

            # 旧存档（根目录 Save01）+ 较新有效存档（Save/Save02）+ 最新损坏存档（Save/AutoSave01）
            old_save = game_dir / "Save01.rvdata2"
            _write_test_save(old_save)
            os.utime(old_save, (1_700_000_000, 1_700_000_000))

            newer_save = game_dir / "Save" / "Save02.rvdata2"
            _write_test_save(
                newer_save,
                map_ivars={
                    "@custom_hdr": 0,
                    "@screen": None,
                    "@interpreter": None,
                    "@map_id": 7,
                    "@events": {},
                    "@display_x": 1,
                    "@display_y": 2,
                    "@vehicles": [],
                    "@tileset_id": 3,
                },
                player_ivars={
                    "@id": 0,
                    "@x": 10,
                    "@y": 12,
                    "@tile_id": 0,
                    "@character_name": "HeroCustom",
                    "@move_speed": 5,
                    "@opacity": 255,
                    "@direction": 6,
                },
                party_ivars={
                    "@in_battle": False,
                    "@custom_flag": 0,
                    "@gold": 999,
                    "@steps": 88,
                    "@items": {},
                    "@actors": [1, 2],
                },
            )
            os.utime(newer_save, (1_700_000_100, 1_700_000_100))

            corrupt_save = game_dir / "Save" / "AutoSave01.rvdata2"
            corrupt_save.write_bytes(b"\x04\x08corrupted_marshal_stream")
            os.utime(corrupt_save, (1_700_000_200, 1_700_000_200))

            derived = derive_ivar_layout(game_dir)
            self.assertEqual(derived["source"], "save")
            self.assertEqual(derived["save_name"], "Save02.rvdata2")
            self.assertEqual(derived["character_name_hint"], "HeroCustom")
            self.assertEqual(derived["game_map"]["numiv"], 9)
            self.assertEqual(derived["game_map"]["ivars"]["@map_id"], 3)
            self.assertEqual(derived["game_map"]["ivars"]["@tileset_id"], 8)
            self.assertEqual(derived["game_player"]["ivars"]["@character_name"], 4)
            self.assertEqual(derived["game_player"]["ivars"]["@direction"], 7)
            self.assertEqual(derived["game_party"]["ivars"]["@gold"], 2)
            self.assertEqual(derived["game_party"]["container_type_tags"], {"@items": 0x08, "@actors": 0x07})

            # 不存在的目录抛出 FileNotFoundError
            with self.assertRaises(FileNotFoundError):
                derive_ivar_layout(game_dir / "does_not_exist")

    def test_read_live_map_rfloat_fixnum_expansion_and_decoy_filtering(self) -> None:
        pid = 2001
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            _write_test_map_data(game_dir)
            _write_test_save(game_dir / "Save" / "Save01.rvdata2")  # Game_Map base_n = 28

            backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap = _Ruby32HeapBuilder()

            cls_map = heap.alloc_rclass()
            cls_hash = heap.alloc_rclass()
            cls_array = heap.alloc_rclass()
            cls_float = heap.alloc_rclass()
            not_a_class = heap.alloc_rbasic(0x01, 0)  # T_OBJECT 而非 T_CLASS

            events_hash = heap.alloc_rhash(cls_hash)
            vehicles_arr = heap.alloc_rarray(cls_array)
            dx_float = heap.alloc_rfloat(cls_float, 12.5)
            dy_float = heap.alloc_rfloat(cls_float, 8.25)

            # 构造多种诱饵对象，全部必须被精确过滤
            decoy_slots = [_QNIL] * 28
            decoy_slots[2] = _fixnum(9)
            decoy_slots[3] = events_hash
            decoy_slots[4] = dx_float
            decoy_slots[5] = dy_float
            decoy_slots[6] = vehicles_arr
            decoy_slots[9] = _fixnum(1)

            # 诱饵 1：嵌入标志 ROBJECT_EMBED (0x2000)
            heap.alloc_robject(cls_map, decoy_slots, flags=0x2001)
            # 诱饵 2：高 16 位非零
            heap.alloc_robject(cls_map, decoy_slots, flags=0x0001_0001)
            # 诱饵 3：klass 非 T_CLASS
            heap.alloc_robject(not_a_class, decoy_slots, flags=0x01)
            # 诱饵 4：map_id == 0（非法）
            bad_mid_slots = list(decoy_slots)
            bad_mid_slots[2] = _fixnum(0)
            heap.alloc_robject(cls_map, bad_mid_slots, flags=0x01)
            # 诱饵 5：@events 指向 T_ARRAY 而非 T_HASH
            bad_ev_slots = list(decoy_slots)
            bad_ev_slots[3] = vehicles_arr
            heap.alloc_robject(cls_map, bad_ev_slots, flags=0x01)

            # 真实 Game_Map：运行态槽位从存档 28 扩容到 33（base_n + 5），display_x/y 为堆 RFloat
            live_slots = [_QNIL] * 33
            live_slots[2] = _fixnum(1)
            live_slots[3] = events_hash
            live_slots[4] = dx_float
            live_slots[5] = dy_float
            live_slots[6] = vehicles_arr
            live_slots[9] = _fixnum(1)
            map_obj_addr, map_ivptr_addr = heap.alloc_robject(cls_map, live_slots, flags=0x01)
            heap.register(backend, pid)

            with VxAceLiveProbe(pid, game_dir=game_dir, backend=backend) as probe:
                info = probe.read_live_map()
                self.assertTrue(info["found"])
                self.assertEqual(info["map_id"], 1)
                self.assertEqual(info["map_name"], "试炼大厅")
                self.assertAlmostEqual(info["display_x"], 12.5)
                self.assertAlmostEqual(info["display_y"], 8.25)
                self.assertEqual(info["tileset_id"], 1)
                self.assertEqual(info["numiv"], 33)
                self.assertEqual(info["object_address"], map_obj_addr)
                self.assertEqual(info["ivptr_address"], map_ivptr_addr)

            # 严格只读 + 零句柄泄漏
            self.assertEqual(backend.open_calls, [(pid, False)])
            self.assertEqual(len(backend.handles), 0)

        # 额外验证 display_x/y 为 Fixnum 形态（未传入 game_dir 使用默认布局）
        pid2 = 2002
        backend2 = MockProcessMemoryBackend(processes=[ProcessInfo(pid2, "Game.exe")])
        heap2 = _Ruby32HeapBuilder()
        cls_map2 = heap2.alloc_rclass()
        events2 = heap2.alloc_rhash(heap2.alloc_rclass())
        vehicles2 = heap2.alloc_rarray(heap2.alloc_rclass())
        slots2 = [_QNIL] * 28
        slots2[2] = _fixnum(3)
        slots2[3] = events2
        slots2[4] = _fixnum(6)
        slots2[5] = _fixnum(4)
        slots2[6] = vehicles2
        slots2[9] = _fixnum(2)
        heap2.alloc_robject(cls_map2, slots2, flags=0x01)
        heap2.register(backend2, pid2)

        with VxAceLiveProbe(pid2, backend=backend2) as probe2:
            info2 = probe2.read_live_map()
            self.assertTrue(info2["found"])
            self.assertEqual(info2["map_id"], 3)
            self.assertEqual(info2["map_name"], "")
            self.assertEqual(info2["display_x"], 6)
            self.assertEqual(info2["display_y"], 4)
            self.assertEqual(info2["tileset_id"], 2)
        self.assertEqual(len(backend2.handles), 0)

    def test_read_live_player_path_a_embedded_and_heap_rstring(self) -> None:
        # 1. 嵌入 RString（"Main01_cip"，10 字节）+ 排除同名 Game_Event（@id=7）
        pid = 2101
        backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
        heap = _Ruby32HeapBuilder()
        cls_str = heap.alloc_rclass()
        rstr_embed = heap.alloc_embedded_rstring(cls_str, "Main01_cip")

        # 诱饵 1：共享同一 RString 的事件对象（@id = 7 != 0）
        ev_slots = [_QNIL] * 20
        ev_slots[0] = _fixnum(7)
        ev_slots[1] = _fixnum(20)
        ev_slots[2] = _fixnum(20)
        ev_slots[5] = _fixnum(0)
        ev_slots[6] = rstr_embed
        ev_slots[8] = _fixnum(3)
        ev_slots[13] = _fixnum(255)
        ev_slots[15] = _fixnum(2)
        heap.alloc_ivptr(ev_slots)

        # 诱饵 2：x 越界（500 > 400）
        oob_slots = list(ev_slots)
        oob_slots[0] = _fixnum(0)
        oob_slots[1] = _fixnum(500)
        heap.alloc_ivptr(oob_slots)

        # 真实 Game_Player ivptr
        pl_slots = [_QNIL] * 20
        pl_slots[0] = _fixnum(0)
        pl_slots[1] = _fixnum(14)
        pl_slots[2] = _fixnum(9)
        pl_slots[5] = _fixnum(0)
        pl_slots[6] = rstr_embed
        pl_slots[8] = _fixnum(4)
        pl_slots[13] = _fixnum(255)
        pl_slots[15] = _fixnum(6)
        pl_ivptr = heap.alloc_ivptr(pl_slots)
        heap.register(backend, pid)

        with VxAceLiveProbe(pid, backend=backend) as probe:
            player = probe.read_live_player(character_name="Main01_cip")
            self.assertTrue(player["found"])
            self.assertEqual(player["source"], "live_player_memory")
            self.assertEqual(player["match_strategy"], "character_name_anchor")
            self.assertEqual(player["x"], 14)
            self.assertEqual(player["y"], 9)
            self.assertEqual(player["direction"], 6)
            self.assertEqual(player["move_speed"], 4)
            self.assertEqual(player["character_name"], "Main01_cip")
            self.assertEqual(player["ivptr_address"], pl_ivptr)
            self.assertEqual(player["rstring_address"], rstr_embed)
        self.assertEqual(len(backend.handles), 0)

        # 2. 堆 RString（长角色名 > 11 字节，RSTRING_NOEMBED）
        pid2 = 2102
        long_name = "Hero_Long_Sprite_Name_01"
        backend2 = MockProcessMemoryBackend(processes=[ProcessInfo(pid2, "Game.exe")])
        heap2 = _Ruby32HeapBuilder()
        cls_str2 = heap2.alloc_rclass()
        rstr_heap, _ = heap2.alloc_heap_rstring(cls_str2, long_name)

        pl2_slots = [_QNIL] * 20
        pl2_slots[0] = _fixnum(0)
        pl2_slots[1] = _fixnum(3)
        pl2_slots[2] = _fixnum(22)
        pl2_slots[5] = _fixnum(0)
        pl2_slots[6] = rstr_heap
        pl2_slots[8] = _fixnum(5)
        pl2_slots[13] = _fixnum(255)
        pl2_slots[15] = _fixnum(8)
        pl2_ivptr = heap2.alloc_ivptr(pl2_slots)
        heap2.register(backend2, pid2)

        with VxAceLiveProbe(pid2, backend=backend2) as probe2:
            player2 = probe2.read_live_player(character_name=long_name)
            self.assertTrue(player2["found"])
            self.assertEqual(player2["source"], "live_player_memory")
            self.assertEqual(player2["match_strategy"], "character_name_anchor")
            self.assertEqual((player2["x"], player2["y"]), (3, 22))
            self.assertEqual(player2["direction"], 8)
            self.assertEqual(player2["move_speed"], 5)
            self.assertEqual(player2["ivptr_address"], pl2_ivptr)
            self.assertEqual(player2["rstring_address"], rstr_heap)
        self.assertEqual(len(backend2.handles), 0)

    def test_read_live_player_path_b_robject_and_path_c_estimate(self) -> None:
        # 路径 B：无 character_name，通过 Game_Player RObject numiv 候选精确扫描定位
        pid = 2201
        backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
        heap = _Ruby32HeapBuilder()
        cls_player = heap.alloc_rclass()
        cls_str = heap.alloc_rclass()
        rstr_hero = heap.alloc_embedded_rstring(cls_str, "HeroB")

        # 诱饵 Game_Event（@id=2）与非法朝向对象（@direction=5）
        ev_slots = [_QNIL] * 45
        ev_slots[0] = _fixnum(2)
        ev_slots[1] = _fixnum(5)
        ev_slots[2] = _fixnum(5)
        ev_slots[5] = _fixnum(0)
        ev_slots[8] = _fixnum(4)
        ev_slots[13] = _fixnum(255)
        ev_slots[15] = _fixnum(2)
        heap.alloc_robject(cls_player, ev_slots)

        bad_dir_slots = list(ev_slots)
        bad_dir_slots[0] = _fixnum(0)
        bad_dir_slots[15] = _fixnum(5)
        heap.alloc_robject(cls_player, bad_dir_slots)

        # 真实 Game_Player RObject（运行态扩容到 47）
        pl_slots = [_QNIL] * 47
        pl_slots[0] = _fixnum(0)
        pl_slots[1] = _fixnum(7)
        pl_slots[2] = _fixnum(5)
        pl_slots[5] = _fixnum(0)
        pl_slots[6] = rstr_hero
        pl_slots[8] = _fixnum(5)
        pl_slots[13] = _fixnum(255)
        pl_slots[15] = _fixnum(8)
        pl_obj_addr, pl_ivptr_addr = heap.alloc_robject(cls_player, pl_slots)
        heap.register(backend, pid)

        with VxAceLiveProbe(pid, backend=backend) as probe:
            player = probe.read_live_player()
            self.assertTrue(player["found"])
            self.assertEqual(player["source"], "live_player_memory")
            self.assertEqual(player["match_strategy"], "robject_numiv_scan")
            self.assertEqual((player["x"], player["y"]), (7, 5))
            self.assertEqual(player["direction"], 8)
            self.assertEqual(player["move_speed"], 5)
            self.assertEqual(player["character_name"], "HeroB")
            self.assertEqual(player["object_address"], pl_obj_addr)
            self.assertEqual(player["ivptr_address"], pl_ivptr_addr)
            self.assertEqual(player["numiv"], 47)
        self.assertEqual(len(backend.handles), 0)

        # 路径 C：内存中未命中 Game_Player，按 map_snapshot 视野中心估算 + 无快照时不可用
        pid_empty = 2202
        backend_empty = MockProcessMemoryBackend(processes=[ProcessInfo(pid_empty, "Game.exe")])
        backend_empty.add_region(pid_empty, 0x2000_0000, b"\x00" * 4096, writable=True)

        with VxAceLiveProbe(pid_empty, backend=backend_empty) as probe_empty:
            est = probe_empty.read_live_player(
                map_snapshot={"found": True, "display_x": 4.5, "display_y": 3.0}
            )
            self.assertTrue(est["found"])
            self.assertEqual(est["source"], "display_estimate")
            self.assertEqual(est["x"], 14)
            self.assertEqual(est["y"], 10)
            self.assertIsNone(est["direction"])

            missing = probe_empty.read_live_player()
            self.assertFalse(missing["found"])
            self.assertEqual(missing["source"], "unavailable")
            self.assertIsNone(missing["x"])
            self.assertIsNone(missing["y"])
        self.assertEqual(len(backend_empty.handles), 0)

    def test_read_live_party_in_battle_and_save_container_disambiguation(self) -> None:
        pid = 2301
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            _write_test_save(game_dir / "Save" / "Save01.rvdata2")

            backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap = _Ruby32HeapBuilder()
            cls_party = heap.alloc_rclass()
            cls_hash = heap.alloc_rclass()
            cls_array = heap.alloc_rclass()

            # 诱饵 RObject：有相同 numiv 和合法 in_battle/gold/steps，但缺少背包 Hash 与队伍 Array
            decoy_slots = [_QNIL] * 12
            decoy_slots[0] = _QFALSE
            decoy_slots[2] = _fixnum(11)
            decoy_slots[3] = _fixnum(22)
            heap.alloc_robject(cls_party, decoy_slots)

            # 真实 Game_Party：带 @actors(T_ARRAY) 与 @items/@weapons/@armors(T_HASH)，且 in_battle=Qtrue
            party_slots = [_QNIL] * 12
            party_slots[0] = _QTRUE
            party_slots[2] = _fixnum(12345)
            party_slots[3] = _fixnum(678)
            party_slots[6] = heap.alloc_rarray(cls_array)
            party_slots[7] = heap.alloc_rhash(cls_hash)
            party_slots[8] = heap.alloc_rhash(cls_hash)
            party_slots[9] = heap.alloc_rhash(cls_hash)
            party_obj_addr, _ = heap.alloc_robject(cls_party, party_slots)
            heap.register(backend, pid)

            with VxAceLiveProbe(pid, game_dir=game_dir, backend=backend) as probe:
                party = probe.read_live_party()
                self.assertTrue(party["found"])
                self.assertEqual(party["gold"], 12345)
                self.assertEqual(party["steps"], 678)
                self.assertTrue(party["in_battle"])
                self.assertEqual(party["object_address"], party_obj_addr)
            self.assertEqual(len(backend.handles), 0)

    def test_get_overview_end_to_end_with_route_and_custom_shifted_layout(self) -> None:
        pid = 2401
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            _write_test_map_data(game_dir)
            # 故意使用非默认偏移的自定义存档布局，验证端到端自动校准
            _write_test_save(
                game_dir / "Save" / "Save01.rvdata2",
                map_ivars={
                    "@mod_header": 0,
                    "@screen": None,
                    "@interpreter": None,
                    "@map_id": 1,
                    "@events": {},
                    "@display_x": 0,
                    "@display_y": 0,
                    "@vehicles": [],
                    "@tileset_id": 1,
                    "@extra": 0,
                },
                player_ivars={
                    "@id": 0,
                    "@pad_a": 0,
                    "@x": 1,
                    "@y": 1,
                    "@tile_id": 0,
                    "@character_name": "Main01_cip",
                    "@move_speed": 4,
                    "@opacity": 255,
                    "@direction": 6,
                    "@pad_b": 0,
                },
                party_ivars={
                    "@in_battle": False,
                    "@pad_p": 0,
                    "@gold": 5000,
                    "@steps": 42,
                    "@actors": [1],
                    "@items": {},
                    "@weapons": {},
                    "@armors": {},
                },
            )

            backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap = _Ruby32HeapBuilder()
            cls_map = heap.alloc_rclass()
            cls_player = heap.alloc_rclass()
            cls_party = heap.alloc_rclass()
            cls_hash = heap.alloc_rclass()
            cls_array = heap.alloc_rclass()
            cls_float = heap.alloc_rclass()
            cls_str = heap.alloc_rclass()

            # Game_Map (10 ivars, 对应自定义存档偏移)
            map_slots = [_QNIL] * 10
            map_slots[3] = _fixnum(1)
            map_slots[4] = heap.alloc_rhash(cls_hash)
            map_slots[5] = heap.alloc_rfloat(cls_float, 0.0)
            map_slots[6] = heap.alloc_rfloat(cls_float, 0.0)
            map_slots[7] = heap.alloc_rarray(cls_array)
            map_slots[8] = _fixnum(1)
            heap.alloc_robject(cls_map, map_slots)

            # Game_Player (10 ivars, 嵌入 RString "Main01_cip")
            rstr_char = heap.alloc_embedded_rstring(cls_str, "Main01_cip")
            pl_slots = [_QNIL] * 10
            pl_slots[0] = _fixnum(0)
            pl_slots[2] = _fixnum(1)
            pl_slots[3] = _fixnum(1)
            pl_slots[4] = _fixnum(0)
            pl_slots[5] = rstr_char
            pl_slots[6] = _fixnum(4)
            pl_slots[7] = _fixnum(255)
            pl_slots[8] = _fixnum(6)
            heap.alloc_robject(cls_player, pl_slots)

            # Game_Party (8 ivars)
            pt_slots = [_QNIL] * 8
            pt_slots[0] = _QFALSE
            pt_slots[2] = _fixnum(5000)
            pt_slots[3] = _fixnum(42)
            pt_slots[4] = heap.alloc_rarray(cls_array)
            pt_slots[5] = heap.alloc_rhash(cls_hash)
            pt_slots[6] = heap.alloc_rhash(cls_hash)
            pt_slots[7] = heap.alloc_rhash(cls_hash)
            heap.alloc_robject(cls_party, pt_slots)
            heap.register(backend, pid)

            with VxAceLiveProbe(pid, game_dir=game_dir, backend=backend) as probe:
                ov_plain = probe.get_overview(include_route=False)
                self.assertEqual(ov_plain["engine"], "vxace")
                self.assertEqual(ov_plain["mode"], "live_native")
                self.assertEqual(ov_plain["pid"], pid)
                self.assertEqual(ov_plain["layout_source"], "save")
                self.assertIsNone(ov_plain["route"])
                self.assertEqual(ov_plain["map"]["map_id"], 1)
                self.assertEqual(ov_plain["map"]["map_name"], "试炼大厅")
                self.assertEqual((ov_plain["player"]["x"], ov_plain["player"]["y"]), (1, 1))
                self.assertEqual(ov_plain["player"]["source"], "live_player_memory")
                self.assertEqual(ov_plain["party"]["gold"], 5000)
                self.assertEqual(ov_plain["party"]["steps"], 42)
                self.assertFalse(ov_plain["party"]["in_battle"])

                # include_route=True（自动汇总传送门绕墙路线：(1,1)->(4,1) 绕开 (2,1) 墙需 5 步）
                ov_route = probe.get_overview(include_route=True, max_transfer_routes=4)
                route = ov_route["route"]
                self.assertIsNotNone(route)
                self.assertEqual(route["map_id"], 1)
                self.assertEqual(route["start"], [1, 1])
                self.assertEqual(len(route["transfers"]), 1)
                tr = route["transfers"][0]
                self.assertEqual(tr["target_map_id"], 2)
                self.assertEqual(tr["target_map_name"], "王座回廊")
                self.assertTrue(tr["reachable"])
                self.assertEqual(tr["steps"], 5)

                # 指定明确 goal=(4, 1)
                ov_goal = probe.get_overview(include_route=True, goal=(4, 1))
                self.assertTrue(ov_goal["route"]["reachable"])
                self.assertEqual(ov_goal["route"]["steps"], 5)
                self.assertEqual(ov_goal["route"]["path"][0], [1, 1])
                self.assertEqual(ov_goal["route"]["path"][-1], [4, 1])

            self.assertEqual(backend.open_calls, [(pid, False)])
            self.assertEqual(len(backend.handles), 0)

    def test_get_overview_multivolume_over_map_1435_live_route(self) -> None:
        """验证活体探针对超 999 多卷地图（Data/Map/Data/Map435.rvdata2）能同时解析地图名并算出 BFS 路线。"""
        pid = 2402
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            vol1_data = data_dir / "Map" / "Data"
            vol1_data.mkdir(parents=True, exist_ok=True)
            _write_test_map_data(game_dir)

            # 写入分卷 MapInfos 与 Map435（对应全局 map_id=1435）
            vol_infos = {
                435: RubyObject("RPG::MapInfo", {"@name": "扩展森林1F", "@parent_id": 0, "@order": 1}),
                436: RubyObject("RPG::MapInfo", {"@name": "扩展森林2F", "@parent_id": 435, "@order": 2}),
            }
            (vol1_data / "MapInfos.rvdata2").write_bytes(dump_marshal(vol_infos))

            w, h, z = 4, 3, 4
            table_vals = [0] * (w * h * z)
            for y in range(h):
                for x in range(w):
                    table_vals[x + y * w] = 1
            raw_table = struct.pack("<5I", 3, w, h, z, w * h * z) + struct.pack(f"<{w * h * z}h", *table_vals)
            ev1 = RubyObject(
                "RPG::Event",
                {
                    "@id": 1,
                    "@name": "去2F",
                    "@x": 3,
                    "@y": 2,
                    "@pages": [
                        RubyObject(
                            "RPG::Event::Page",
                            {
                                "@condition": RubyObject("RPG::Event::Page::Condition", {}),
                                "@graphic": RubyObject("RPG::Event::Page::Graphic", {"@tile_id": 0, "@character_name": ""}),
                                "@priority_type": 0,
                                "@through": False,
                                "@trigger": 1,
                                "@list": [
                                    RubyObject("RPG::EventCommand", {"@code": 201, "@indent": 0, "@parameters": [0, 1436, 1, 1, 2, 0]}),
                                    RubyObject("RPG::EventCommand", {"@code": 0, "@indent": 0, "@parameters": []}),
                                ],
                            },
                        )
                    ],
                },
            )
            map_obj = RubyObject(
                "RPG::Map",
                {
                    "@display_name": "扩展森林1F",
                    "@tileset_id": 1,
                    "@width": w,
                    "@height": h,
                    "@scroll_type": 0,
                    "@data": RubyUserDef("Table", raw_table),
                    "@events": {1: ev1},
                },
            )
            (vol1_data / "Map435.rvdata2").write_bytes(dump_marshal(map_obj))

            backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap = _Ruby32HeapBuilder()
            cls_map = heap.alloc_rclass()
            cls_player = heap.alloc_rclass()
            cls_hash = heap.alloc_rclass()
            cls_array = heap.alloc_rclass()
            cls_float = heap.alloc_rclass()
            cls_str = heap.alloc_rclass()

            map_slots = [_QNIL] * 28
            map_slots[2] = _fixnum(1435)
            map_slots[3] = heap.alloc_rhash(cls_hash)
            map_slots[4] = heap.alloc_rfloat(cls_float, 0.0)
            map_slots[5] = heap.alloc_rfloat(cls_float, 0.0)
            map_slots[6] = heap.alloc_rarray(cls_array)
            map_slots[9] = _fixnum(1)
            heap.alloc_robject(cls_map, map_slots)

            rstr_char = heap.alloc_embedded_rstring(cls_str, "Main01_cip")
            pl_slots = [_QNIL] * 45
            pl_slots[0] = _fixnum(0)
            pl_slots[1] = _fixnum(0)
            pl_slots[2] = _fixnum(0)
            pl_slots[5] = _fixnum(0)
            pl_slots[6] = rstr_char
            pl_slots[8] = _fixnum(4)
            pl_slots[13] = _fixnum(255)
            pl_slots[15] = _fixnum(2)
            heap.alloc_robject(cls_player, pl_slots)
            heap.register(backend, pid)

            with VxAceLiveProbe(pid, game_dir=game_dir, backend=backend) as probe:
                ov = probe.get_overview(include_route=True)
                self.assertEqual(ov["map"]["map_id"], 1435)
                self.assertEqual(ov["map"]["map_name"], "扩展森林1F")
                self.assertNotIn("route_error", ov)
                self.assertIsNotNone(ov["route"])
                self.assertEqual(ov["route"]["map_name"], "扩展森林1F")
                self.assertEqual(ov["route"]["transfers"][0]["target_map_id"], 1436)
                self.assertEqual(ov["route"]["transfers"][0]["target_map_name"], "扩展森林2F")
                self.assertEqual(ov["route"]["transfers"][0]["steps"], 5)
            self.assertEqual(len(backend.handles), 0)

    def test_external_slot_lifecycle_exception_safety_and_error_boundaries(self) -> None:
        pid = 2501
        backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
        backend.add_region(pid, 0x2000_0000, struct.pack("<I", 0xDEADBEEF) + b"\x00" * 4092, writable=True)

        # 1. 外部传入 slot：owns_slot=False，退出 probe 不关闭外部 slot
        ext_slot = NativeProcessSlot("ext:2501", pid, backend=backend, inspect_only=True, pointer_size=4)
        try:
            with VxAceLiveProbe(pid, slot=ext_slot) as probe:
                self.assertFalse(probe.owns_slot)
                self.assertFalse(probe.closed)
                self.assertFalse(probe.read_live_map()["found"])
                self.assertFalse(probe.read_live_party()["found"])
            self.assertTrue(probe.closed)
            with self.assertRaises(VxAceLiveError):
                probe.read_live_map()
            # 外部 slot 仍可用
            self.assertEqual(ext_slot.inspect("0x20000000:u32")["value"], 0xDEADBEEF)
            self.assertEqual(len(backend.handles), 1)
        finally:
            ext_slot.close()
        self.assertEqual(len(backend.handles), 0)

        # 2. 自建 slot 在 with 块内抛出异常时仍必关句柄，且二次 close 幂等
        with self.assertRaises(RuntimeError):
            with VxAceLiveProbe(pid, backend=backend) as owned_probe:
                self.assertTrue(owned_probe.owns_slot)
                self.assertTrue(owned_probe.slot.inspect_only)
                self.assertEqual(owned_probe.slot.pointer_size, 4)
                raise RuntimeError("boom")
        self.assertTrue(owned_probe.closed)
        owned_probe.close()  # 幂等
        self.assertEqual(len(backend.handles), 0)

        # 3. 参数校验与反作弊/进程不存在错误边界
        for bad_pid in (0, -5, True, "2501"):
            with self.assertRaises(ValueError):
                VxAceLiveProbe(bad_pid, backend=backend)  # type: ignore[arg-type]

        with self.assertRaises(VxAceLiveError):
            VxAceLiveProbe(9999, backend=backend)

        ac_backend = MockProcessMemoryBackend(
            processes=[
                ProcessInfo(pid, "Game.exe"),
                ProcessInfo(8888, "EasyAntiCheat.exe"),
            ]
        )
        with self.assertRaises(VxAceLiveError):
            VxAceLiveProbe(pid, backend=ac_backend)

        # 外部 slot PID 不匹配 -> ValueError
        ext_slot2 = NativeProcessSlot("ext2:2501", pid, backend=backend, inspect_only=True, pointer_size=4)
        try:
            with self.assertRaises(ValueError):
                VxAceLiveProbe(pid + 1, slot=ext_slot2)
        finally:
            ext_slot2.close()

        # get_overview 参数边界 + 缺失地图文件降级返回 route_error 而不丢在线快照
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            # 创建 Data/ 但故意不创建 Map099.rvdata2
            (game_dir / "Data").mkdir()
            heap = _Ruby32HeapBuilder()
            cls_map = heap.alloc_rclass()
            slots_map = [_QNIL] * 28
            slots_map[2] = _fixnum(99)
            slots_map[3] = heap.alloc_rhash(heap.alloc_rclass())
            slots_map[4] = _fixnum(0)
            slots_map[5] = _fixnum(0)
            slots_map[6] = heap.alloc_rarray(heap.alloc_rclass())
            heap.alloc_robject(cls_map, slots_map)

            backend_miss = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap.register(backend_miss, pid)
            with VxAceLiveProbe(pid, game_dir=game_dir, backend=backend_miss) as probe_miss:
                with self.assertRaises(ValueError):
                    probe_miss.get_overview(include_route=1)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    probe_miss.get_overview(include_route=True, goal=(True, 1))  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    probe_miss.get_overview(max_transfer_routes=-1)

                ov = probe_miss.get_overview(include_route=True)
                self.assertTrue(ov["map"]["found"])
                self.assertEqual(ov["map"]["map_id"], 99)
                self.assertTrue(ov["player"]["found"])
                self.assertEqual(ov["player"]["source"], "display_estimate")
                self.assertIsNone(ov["route"])
                self.assertIn("route_error", ov)
            self.assertEqual(len(backend_miss.handles), 0)

    def test_exact_only_anchors_early_stop_stale_player_and_party_fallback(self) -> None:
        """验证大进程性能红线：永不使用 range 锚点、命中即停、旧玩家消歧与 Party 降级回退。"""
        pid = 2601
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            # 存档声明了 @items/@actors 容器，但模拟内存故意不填容器以验证降级回退
            _write_test_save(game_dir / "Save" / "Save01.rvdata2")

            backend = MockProcessMemoryBackend(processes=[ProcessInfo(pid, "Game.exe")])
            heap = _Ruby32HeapBuilder()
            cls_map = heap.alloc_rclass()
            cls_party = heap.alloc_rclass()
            cls_str = heap.alloc_rclass()

            # Game_Map (numiv = 28 == base_n，应在第 1 次 scan_struct 就命中并早停)
            map_slots = [_QNIL] * 28
            map_slots[2] = _fixnum(1)
            map_slots[3] = heap.alloc_rhash(heap.alloc_rclass())
            map_slots[4] = _fixnum(10)
            map_slots[5] = _fixnum(5)
            map_slots[6] = heap.alloc_rarray(heap.alloc_rclass())
            map_slots[9] = _fixnum(1)
            heap.alloc_robject(cls_map, map_slots)

            # 两个带相同 character_name 的 Game_Player：第一个是离屏旧残影 (1, 1)，第二个在当前视野中心 (20, 12)
            rstr_stale = heap.alloc_embedded_rstring(cls_str, "Main01_cip")
            stale_slots = [_QNIL] * 20
            stale_slots[0] = _fixnum(0)
            stale_slots[1] = _fixnum(1)
            stale_slots[2] = _fixnum(1)
            stale_slots[5] = _fixnum(0)
            stale_slots[6] = rstr_stale
            stale_slots[8] = _fixnum(4)
            stale_slots[13] = _fixnum(255)
            stale_slots[15] = _fixnum(2)
            heap.alloc_ivptr(stale_slots)

            rstr_live = heap.alloc_embedded_rstring(cls_str, "Main01_cip")
            live_slots = list(stale_slots)
            live_slots[1] = _fixnum(20)
            live_slots[2] = _fixnum(12)
            live_slots[6] = rstr_live
            live_slots[15] = _fixnum(6)
            heap.alloc_ivptr(live_slots)

            # 最小 Game_Party（未挂 @items/@actors 容器，但 core 字段齐全）
            party_slots = [_QNIL] * 12
            party_slots[0] = _QFALSE
            party_slots[2] = _fixnum(777)
            party_slots[3] = _fixnum(33)
            heap.alloc_robject(cls_party, party_slots)
            heap.register(backend, pid)

            real_slot = NativeProcessSlot("spy:2601", pid, backend=backend, inspect_only=True, pointer_size=4)
            recorded_anchors: list[dict[str, object]] = []

            class _SpySlot:
                def __init__(self, inner: NativeProcessSlot) -> None:
                    self._inner = inner
                    self.pid = inner.pid
                    self.pointer_size = inner.pointer_size

                def inspect(self, path: str = ".") -> dict[str, object]:
                    return self._inner.inspect(path)

                def scan_first(self, **kwargs: object) -> dict[str, object]:
                    return self._inner.scan_first(**kwargs)

                def scan_struct(self, **kwargs: object) -> dict[str, object]:
                    anchor = kwargs.get("anchor")
                    if isinstance(anchor, dict):
                        recorded_anchors.append(dict(anchor))
                    return self._inner.scan_struct(**kwargs)

            try:
                spy = _SpySlot(real_slot)
                with VxAceLiveProbe(pid, game_dir=game_dir, slot=spy) as probe:
                    map_info = probe.read_live_map()
                    self.assertTrue(map_info["found"])
                    # 命中 base_n=28 后立即早停，仅触发 1 次 scan_struct
                    self.assertEqual(len(recorded_anchors), 1)
                    self.assertEqual(recorded_anchors[0]["mode"], "exact")
                    self.assertEqual(recorded_anchors[0]["value"], 28)

                    # 借助 map_snapshot(display=10,5 -> 视野中心 19.5,12.0) 自动跳过离屏残影，锁定 (20, 12)
                    pl_info = probe.read_live_player(map_snapshot=map_info)
                    self.assertTrue(pl_info["found"])
                    self.assertEqual((pl_info["x"], pl_info["y"]), (20, 12))
                    self.assertEqual(pl_info["direction"], 6)

                    # Game_Party 严格容器模式未命中后平滑降级为核心字段模式
                    pt_info = probe.read_live_party()
                    self.assertTrue(pt_info["found"])
                    self.assertEqual(pt_info["gold"], 777)
                    self.assertEqual(pt_info["steps"], 33)

                # 全部 scan_struct 调用严禁出现 mode="range"
                self.assertTrue(recorded_anchors)
                self.assertTrue(all(a.get("mode") == "exact" for a in recorded_anchors))
            finally:
                real_slot.close()
            self.assertEqual(len(backend.handles), 0)

    def test_resolve_readonly_game_dir_mtool_wrapper_unc_guard_and_write_redline(self) -> None:
        from jizai_rpg.vxace import VxAceWorkspace
        from jizai_rpg.vxace_live import resolve_process_game_dir, resolve_readonly_game_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve(strict=True)
            real_game = root / "RealGame"
            _write_test_map_data(real_game)
            (real_game / "Game.exe").write_bytes(b"MZ_FAKE")

            # 1. 直接指向真实游戏目录或 Game.exe
            direct = resolve_readonly_game_dir(real_game / "Game.exe")
            self.assertIsNotNone(direct)
            assert direct is not None
            self.assertEqual(Path(direct["resolved_game_dir"]), real_game.resolve())
            self.assertFalse(direct["via_symlink_wrapper"])

            # 2. find_vxace_processes 自动带出真实目录字段（并支持 resolve_process_game_dir）
            backend = MockProcessMemoryBackend(
                processes=[
                    ProcessInfo(7001, "Game.exe", str(real_game / "Game.exe")),
                    ProcessInfo(7002, "custom_engine.exe", str(real_game / "Game.exe")),
                ]
            )
            found = find_vxace_processes(backend=backend)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]["pid"], 7001)
            self.assertEqual(Path(found[0]["resolved_game_dir"]), real_game.resolve())
            self.assertFalse(found[0]["via_symlink_wrapper"])
            by_pid = resolve_process_game_dir(7002, backend=backend)
            self.assertIsNotNone(by_pid)
            assert by_pid is not None
            self.assertEqual(Path(by_pid["resolved_game_dir"]), real_game.resolve())

            # 3. 模拟 MTool 临时包装目录（Data/ 为联接/软链指向 real_game/Data）
            wrapper = root / "MTool_Game_Tmp" / "abc123"
            wrapper.mkdir(parents=True)
            (wrapper / "Game.exe").write_bytes(b"MZ_WRAP")
            wrapper_data = wrapper / "Data"
            wrapper_data.mkdir()

            orig_is_link = vxace_live_mod._is_link_or_junction
            orig_resolve = Path.resolve

            def _fake_is_link(p: Path) -> bool:
                if p == wrapper_data:
                    return True
                return orig_is_link(p)

            def _fake_resolve(self_p: Path, *args: object, **kwargs: object) -> Path:
                if self_p == wrapper_data:
                    return (real_game / "Data").resolve()
                return orig_resolve(self_p, *args, **kwargs)  # type: ignore[arg-type]

            link_prefix = "\\\\?\\" if os.name == "nt" else ""
            with (
                patch.object(vxace_live_mod, "_is_link_or_junction", side_effect=_fake_is_link),
                patch.object(os, "readlink", return_value=link_prefix + str(real_game / "Data")),
                patch.object(Path, "resolve", _fake_resolve),
            ):
                wrapped = resolve_readonly_game_dir(wrapper / "Game.exe")
                self.assertIsNotNone(wrapped)
                assert wrapped is not None
                self.assertTrue(wrapped["via_symlink_wrapper"])
                self.assertEqual(Path(wrapped["resolved_game_dir"]), real_game.resolve())

                # find_vxace_processes 也自动提取 MTool 真实根目录
                wrap_backend = MockProcessMemoryBackend(
                    processes=[ProcessInfo(8888, "Game.exe", str(wrapper / "Game.exe"))]
                )
                wrap_found = find_vxace_processes(backend=wrap_backend)
                self.assertEqual(len(wrap_found), 1)
                self.assertTrue(wrap_found[0]["via_symlink_wrapper"])
                self.assertEqual(Path(wrap_found[0]["resolved_game_dir"]), real_game.resolve())

            # 4. 安全边界：UNC / 设备路径与指向 UNC 的联接目标必须被直接拒绝，绝不触发 resolve()
            with patch.object(Path, "resolve", side_effect=AssertionError("must not resolve UNC")):
                for bad in (
                    r"\\attacker.invalid\share\Game.exe",
                    "//attacker.invalid/share/Game.exe",
                    r"\\?\UNC\attacker.invalid\share\Game.exe",
                    r"\\.\pipe\game",
                ):
                    self.assertIsNone(resolve_readonly_game_dir(bad))

            with (
                patch.object(vxace_live_mod, "_is_link_or_junction", side_effect=_fake_is_link),
                patch.object(os, "readlink", return_value=r"\\?\UNC\attacker.invalid\share\Data"),
            ):
                self.assertIsNone(resolve_readonly_game_dir(wrapper))

            # 5. 硬红线：写侧 VxAceWorkspace 严禁放行软链 Data 目录
            orig_is_symlink = Path.is_symlink

            def _fake_data_symlink(self_p: Path) -> bool:
                if self_p == wrapper_data:
                    return True
                return orig_is_symlink(self_p)

            with patch.object(Path, "is_symlink", _fake_data_symlink):
                ws = VxAceWorkspace(wrapper)
                with self.assertRaises(ValueError):
                    ws.load_database()


if __name__ == "__main__":
    unittest.main()
