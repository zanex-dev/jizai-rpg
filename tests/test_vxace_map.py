"""洁净室单元测试：VX Ace 离线地图通行度、事件摘要与 BFS 寻路模块（`vxace_map`）。

全部 `.rvdata2` 测试夹具均使用 `MarshalWriter` / `dump_marshal` 在 `tempfile.TemporaryDirectory()` 内合成，
零第三方依赖、零外部游戏资产、零真实文件写盘残留。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from jizai_rpg.marshal48 import (
    MarshalWriter,
    RubyObject,
    RubyShared,
    RubyUserDef,
    dump_marshal,
)
from jizai_rpg.vxace import VxAceError
from jizai_rpg.vxace_map import (
    DIRECTION_BIT,
    VxAceMapData,
    analyze_map_routes,
    find_shortest_path,
    load_vxace_map,
)


def _pack_table_1d(values: list[int]) -> RubyUserDef:
    """按 RGSS3 `Table` 1D 小端格式打包无符号 16 位位掩码数组。"""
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
    default_z0: int = 0,
) -> RubyUserDef:
    """按 RGSS3 `Table` 3D 小端格式打包地图瓦片（`x + y*w + z*w*h`）。"""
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


def _make_cmd(code: int, params: list[object] | None = None, indent: int = 0) -> RubyObject:
    return RubyObject(
        "RPG::EventCommand",
        {
            "@code": code,
            "@indent": indent,
            "@parameters": params if params is not None else [],
        },
    )


def _make_page(
    *,
    trigger: int = 0,
    priority_type: int = 0,
    through: bool = False,
    tile_id: int = 0,
    character_name: str = "",
    commands: list[RubyObject] | None = None,
) -> RubyObject:
    cmd_list = list(commands or [])
    cmd_list.append(_make_cmd(0, []))
    return RubyObject(
        "RPG::Event::Page",
        {
            "@condition": RubyObject("RPG::Event::Page::Condition", {}),
            "@graphic": RubyObject(
                "RPG::Event::Page::Graphic",
                {
                    "@tile_id": tile_id,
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
            "@list": cmd_list,
        },
    )


def _make_event(
    ev_id: int,
    name: str,
    x: int,
    y: int,
    pages: list[RubyObject],
) -> RubyObject:
    return RubyObject(
        "RPG::Event",
        {
            "@id": ev_id,
            "@name": name,
            "@x": x,
            "@y": y,
            "@pages": pages,
        },
    )


def _write_tilesets(
    data_dir: Path,
    tilesets: list[RubyObject | None],
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    writer = MarshalWriter()
    writer.write_object(tilesets)
    (data_dir / "Tilesets.rvdata2").write_bytes(writer.to_bytes())


def _write_map_infos(data_dir: Path, infos: dict[int, str]) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        mid: RubyObject("RPG::MapInfo", {"@name": name, "@parent_id": 0, "@order": idx})
        for idx, (mid, name) in enumerate(infos.items(), start=1)
    }
    (data_dir / "MapInfos.rvdata2").write_bytes(dump_marshal(payload))


def _write_map(
    data_dir: Path,
    map_id: int,
    *,
    width: int,
    height: int,
    zsize: int = 4,
    tileset_id: int = 1,
    scroll_type: int = 0,
    display_name: str = "",
    layers: dict[tuple[int, int, int], int] | None = None,
    default_z0: int = 1,
    events: dict[int, RubyObject] | None = None,
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    map_obj = RubyObject(
        "RPG::Map",
        {
            "@display_name": display_name,
            "@tileset_id": tileset_id,
            "@width": width,
            "@height": height,
            "@scroll_type": scroll_type,
            "@data": _pack_table_3d(width, height, zsize, layers or {}, default_z0=default_z0),
            "@events": events if events is not None else {},
        },
    )
    (data_dir / f"Map{map_id:03d}.rvdata2").write_bytes(dump_marshal(map_obj))


def _standard_flags() -> list[int]:
    """构造常用瓦片掩码表（用于通行度与寻路测试）。

    瓦片定义：
    - 0: 空瓦片（flags[0] 故意设为 0，验证 tid==0 显式跳过而非误判可通）
    - 1: 全向可通地面 (0x00)
    - 2: 全向阻挡墙/水面 (0x0F)
    - 3: 星号瓦片，忽略通行度 (0x10)
    - 4: 星号 + 地形标签高位 (0x1010)
    - 5: 高位地形标签 bit15 且全向可通 (0x8000)
    - 6: 仅下向不可通 (0x01)
    - 7: 仅左向不可通 (0x02)
    - 8: 仅右向不可通 (0x04)
    - 9: 仅上向不可通 (0x08)
    - 10: 上下不可通、左右可通 (0x09)
    - 11: 事件木桥（全向可通 0x00）
    - 12: 事件障碍石（全向阻挡 0x0F）
    """
    flags = [0x00] * 32
    flags[0] = 0x00
    flags[1] = 0x00
    flags[2] = 0x0F
    flags[3] = 0x10
    flags[4] = 0x1010
    flags[5] = 0x8000
    flags[6] = 0x01
    flags[7] = 0x02
    flags[8] = 0x04
    flags[9] = 0x08
    flags[10] = 0x09
    flags[11] = 0x00
    flags[12] = 0x0F
    return flags


class TestVxAceMap(unittest.TestCase):
    """覆盖 RGSS3 通行度、循环卷轴、事件摘要、BFS 最短路与路径安全校验。"""

    def test_load_map_metadata_shared_links_4digit_id_and_missing_map_infos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"

            # 故意把 tileset_id=5 放到非下标位置，验证按 @id 回退查找
            _write_tilesets(
                data_dir,
                [
                    None,
                    RubyObject("RPG::Tileset", {"@id": 5, "@name": "洁净迷宫图块", "@flags": _pack_table_1d(_standard_flags())}),
                ],
            )
            shared_char = RubyShared("!Chest")
            ev1 = _make_event(
                1,
                "共享事件",
                2,
                1,
                [
                    _make_page(
                        trigger=0,
                        priority_type=1,
                        character_name="",
                        commands=[_make_cmd(101, [shared_char, 0, 0, 2])],
                    )
                ],
            )
            # 在另一个事件里复用同一个 RubyShared 对象（触发 Marshal LINK）
            ev2 = _make_event(
                2,
                "镜像箱",
                3,
                1,
                [
                    RubyObject(
                        "RPG::Event::Page",
                        {
                            "@graphic": RubyObject(
                                "RPG::Event::Page::Graphic",
                                {"@tile_id": 0, "@character_name": shared_char},
                            ),
                            "@trigger": 0,
                            "@priority_type": 1,
                            "@through": False,
                            "@list": [_make_cmd(0, [])],
                        },
                    )
                ],
            )
            _write_map(
                data_dir,
                1005,
                width=5,
                height=4,
                tileset_id=5,
                scroll_type=2,
                display_name="失落回廊",
                events={2: ev2, 1: ev1},
            )

            # 不创建 MapInfos.rvdata2 也能正常加载
            m = load_vxace_map(game_dir, 1005)
            self.assertIsInstance(m, VxAceMapData)
            self.assertEqual(m.map_id, 1005)
            self.assertEqual(m.map_name, "")
            self.assertEqual(m.display_name, "失落回廊")
            self.assertEqual((m.width, m.height, m.zsize), (5, 4, 4))
            self.assertEqual(m.tileset_id, 5)
            self.assertEqual(m.tileset_name, "洁净迷宫图块")
            self.assertEqual(m.scroll_type, 2)
            self.assertEqual([ev.id for ev in m.events], [1, 2])
            self.assertEqual(m.events[1].character_name, "!Chest")
            self.assertIn("chest", m.events[1].tags)
            self.assertEqual(m.blocked_coords, frozenset({(2, 1), (3, 1)}))

            # 补上 MapInfos.rvdata2 后自动解析 map_name
            _write_map_infos(data_dir, {1005: "回廊底层"})
            m2 = load_vxace_map(game_dir, 1005)
            self.assertEqual(m2.map_name, "回廊底层")

    def test_check_passage_layers_star_tiles_high_bits_and_event_tiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [
                    None,
                    RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())}),
                ],
            )

            # 6x2 地图，逐格验证 RGSS3 check_passage 核心规则：
            # (0,0): 全 0 瓦片 -> 全部跳过 -> False
            # (1,0): z0=1(通), z2=3(星号 0x10) -> 跳过 z2 命中 z0 -> True
            # (2,0): z0=3(星号), z1=4(星号 0x1010), z2=0 -> 全跳过 -> False
            # (3,0): z0=1(通), z2=6(下向不可通 0x01) -> 下向 False，右向 True；bit=0x0F 时 z2 既非 0 也非 0x0F，回落 z0 -> True
            # (4,0): z0=2(水/墙 0x0F), z2=1(上层桥 0x00) -> z2 优先覆盖 z0 -> True
            # (5,0): z0=5(高位地形标签 0x8000，低位全 0), z3=2(阴影层，忽略) -> True
            # (0,1): z0=2(水), 事件瓦片 priority=0 tile_id=11(桥 0x00) through=False -> True
            # (1,1): z0=2(水), 事件瓦片 priority=0 tile_id=11 through=True -> 穿透不生效，回落水 -> False
            # (2,1): z0=2(水), 事件瓦片 priority=1 tile_id=11 through=False -> 非下方优先，不生效 -> False
            # (3,1): z0=1(通), 事件瓦片 priority=0 tile_id=12(障碍 0x0F) through=False -> False
            # (4,1): z0=1(通), 事件瓦片 priority=0 tile_id=3(星号) through=False -> 跳过事件瓦片回落 z0 -> True
            layers = {
                (0, 0, 0): 0,
                (1, 0, 0): 1,
                (1, 0, 2): 3,
                (2, 0, 0): 3,
                (2, 0, 1): 4,
                (3, 0, 0): 1,
                (3, 0, 2): 6,
                (4, 0, 0): 2,
                (4, 0, 2): 1,
                (5, 0, 0): 5,
                (5, 0, 3): 2,  # z=3 阴影层不应影响通行度
                (0, 1, 0): 2,
                (1, 1, 0): 2,
                (2, 1, 0): 2,
                (3, 1, 0): 1,
                (4, 1, 0): 1,
                (5, 1, 0): 1,
            }
            events = {
                1: _make_event(1, "事件桥", 0, 1, [_make_page(priority_type=0, tile_id=11, through=False)]),
                2: _make_event(2, "穿透桥", 1, 1, [_make_page(priority_type=0, tile_id=11, through=True)]),
                3: _make_event(3, "同层瓦片", 2, 1, [_make_page(priority_type=1, tile_id=11, through=False)]),
                4: _make_event(4, "事件石头", 3, 1, [_make_page(priority_type=0, tile_id=12, through=False)]),
                5: _make_event(5, "事件星号", 4, 1, [_make_page(priority_type=0, tile_id=3, through=False)]),
            }
            _write_map(
                data_dir,
                1,
                width=6,
                height=2,
                default_z0=0,
                layers=layers,
                events=events,
            )

            m = load_vxace_map(game_dir, 1)
            self.assertFalse(m.check_passage(0, 0, 0x01))
            self.assertTrue(m.check_passage(1, 0, 0x01))
            self.assertFalse(m.check_passage(2, 0, 0x01))
            self.assertFalse(m.check_passage(3, 0, DIRECTION_BIT[2]))
            self.assertTrue(m.check_passage(3, 0, DIRECTION_BIT[6]))
            # 复合 bit 0x0F：z2 flag=0x01 部分受阻不直接 return False，继续落到 z0 flag=0x00 -> True
            self.assertTrue(m.check_passage(3, 0, 0x0F))
            self.assertTrue(m.check_passage(4, 0, 0x01))
            self.assertTrue(m.check_passage(5, 0, 0x01))

            # 事件瓦片优先级与过滤条件
            self.assertTrue(m.check_passage(0, 1, 0x01))
            self.assertFalse(m.check_passage(1, 1, 0x01))
            self.assertFalse(m.check_passage(2, 1, 0x01))
            self.assertFalse(m.check_passage(3, 1, 0x01))
            self.assertTrue(m.check_passage(4, 1, 0x01))

            # 越界坐标与非法 bit 防护
            self.assertFalse(m.check_passage(-1, 0, 0x01))
            self.assertFalse(m.check_passage(6, 0, 0x01))
            for bad_bit in (0, -1, 0x10000, True, False, "1"):
                with self.assertRaises(ValueError):
                    m.check_passage(1, 0, bad_bit)  # type: ignore[arg-type]

    def test_can_step_bidirectional_edge_one_way_blocking_and_avoid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )

            # 4x3 地图：
            # (0,0): flag=0x04(右向封堵) -> 不能从 (0,0) 向右到 (1,0)，也不能从 (1,0) 向左到 (0,0)
            # (2,0): flag=0x02(左向封堵) -> (1,0) 本身全通，但向右进入 (2,0) 时入格反方向(左 bit 0x02)受阻！
            # (0,1): flag=0x01(下向封堵) -> 从 (0,1) 无法直下 (0,2)，需经 (1,1)->(1,2)->(0,2) 绕行 3 步
            # (3,1): 同层阻挡事件 (priority_type=1, through=False)
            # (3,2): 同层穿透事件 (priority_type=1, through=True) -> 不阻挡
            # (2,2): 墙瓦片 (0x0F)
            layers = {
                (0, 0, 0): 8,  # 右封 0x04
                (2, 0, 0): 7,  # 左封 0x02
                (0, 1, 0): 6,  # 下封 0x01
                (2, 2, 0): 2,  # 全阻 0x0F
            }
            events = {
                1: _make_event(1, "守卫", 3, 1, [_make_page(priority_type=1, through=False)]),
                2: _make_event(2, "幽灵", 3, 2, [_make_page(priority_type=1, through=True)]),
                3: _make_event(3, "头顶灯", 1, 1, [_make_page(priority_type=2, through=False)]),
            }
            _write_map(data_dir, 1, width=4, height=3, default_z0=1, layers=layers, events=events)
            m = load_vxace_map(game_dir, 1)

            # 出格 bit 阻挡 & 入格反方向 bit 阻挡
            self.assertFalse(m.can_step(0, 0, 6))  # 出格右封
            self.assertFalse(m.can_step(1, 0, 4))  # 入格反方向(右)封
            self.assertFalse(m.can_step(1, 0, 6))  # 入格(2,0)左封
            self.assertFalse(m.can_step(2, 0, 4))  # 出格(2,0)左封

            # 绕过单边下栏杆：(0,1) 无法直下到 (0,2)，但可绕路 3 步到达
            self.assertFalse(m.can_step(0, 1, 2))
            detour = find_shortest_path(m, (0, 1), (0, 2))
            self.assertTrue(detour["reachable"])
            self.assertEqual(detour["steps"], 3)
            self.assertEqual(detour["path"], [[0, 1], [1, 1], [1, 2], [0, 2]])
            self.assertEqual(detour["vertices"], [[0, 1], [1, 1], [1, 2], [0, 2]])
            self.assertEqual(
                detour["segments"],
                [
                    {"direction": "右", "steps": 1, "to": [1, 1]},
                    {"direction": "下", "steps": 1, "to": [1, 2]},
                    {"direction": "左", "steps": 1, "to": [0, 2]},
                ],
            )

            # 事件阻挡 vs 豁免 vs 穿透 vs 避让 vs 地图真墙（含非对称离开阻挡格）
            self.assertFalse(m.can_step(2, 1, 6))  # (3,1) 守卫阻挡
            self.assertTrue(m.can_step(3, 1, 4))  # 从阻挡格 (3,1) 离开至正常格 (2,1) 允许
            self.assertTrue(m.can_step(2, 1, 6, ignore_event_coords={(3, 1)}))  # 豁免后可进
            self.assertFalse(
                m.can_step(2, 1, 6, ignore_event_coords={(3, 1)}, avoid_coords={(3, 1)})
            )  # avoid 优先拦住
            self.assertTrue(m.can_step(3, 1, 2))  # (3,2) 穿透幽灵不阻挡
            self.assertFalse(m.can_step(1, 2, 6, ignore_event_coords={(2, 2)}))  # 地图墙不可靠 ignore_event 穿透

            with self.assertRaises(ValueError):
                m.can_step(1, 1, 5)

    def test_edge_cases_zsize3_stacked_tile_events_empty_pages_and_nil_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )

            # 1. zsize=3（无阴影层）+ 同一格叠放 2 个事件瓦片（先星号跳过，再桥瓦片放行）+ 空页事件
            events = {
                1: _make_event(1, "顶层星号事件", 1, 0, [_make_page(priority_type=0, tile_id=3, through=False)]),
                2: _make_event(2, "底层事件桥", 1, 0, [_make_page(priority_type=0, tile_id=11, through=False)]),
                3: _make_event(3, "无页空事件", 2, 0, []),
            }
            _write_map(
                data_dir,
                1,
                width=3,
                height=1,
                zsize=3,
                default_z0=1,
                layers={(1, 0, 0): 2},  # 中间格地面是水(不可通)，靠事件 2 的桥瓦片放行
                events=events,
            )
            m = load_vxace_map(game_dir, 1)
            self.assertEqual(m.zsize, 3)
            self.assertTrue(m.check_passage(1, 0, 0x01))
            self.assertEqual(m.events[2].pages_count, 0)
            self.assertIsNone(m.events[2].trigger)
            route = find_shortest_path(m, (0, 0), (2, 0))
            self.assertTrue(route["reachable"])
            self.assertEqual(route["steps"], 2)

            # 2. @events 为 None（Ruby nil）时仍安全解析为空事件集合
            nil_events_map = RubyObject(
                "RPG::Map",
                {
                    "@display_name": "荒野",
                    "@tileset_id": 1,
                    "@width": 2,
                    "@height": 2,
                    "@scroll_type": 0,
                    "@data": _pack_table_3d(2, 2, 4, {}, default_z0=1),
                    "@events": None,
                },
            )
            (data_dir / "Map002.rvdata2").write_bytes(dump_marshal(nil_events_map))
            m2 = load_vxace_map(game_dir, 2)
            self.assertEqual(m2.events, ())
            self.assertEqual(m2.blocked_coords, frozenset())
            report = analyze_map_routes(game_dir, 2, (0, 0))
            self.assertEqual(report["reachable_tile_count"], 4)
            self.assertEqual(report["transfers"], [])
            self.assertEqual(report["other_events"], [])

    def test_scroll_type_0_1_2_3_wrap_around_and_segment_merging(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )

            # 5x5 全通空旷图，测试起点 (4, 4) -> 终点 (0, 0) 与 (4, 0) -> (1, 0)
            for st in (0, 1, 2, 3):
                _write_map(data_dir, st + 1, width=5, height=5, scroll_type=st, default_z0=1)

            m0 = load_vxace_map(game_dir, 1)  # 无循环
            m1 = load_vxace_map(game_dir, 2)  # 竖循环
            m2 = load_vxace_map(game_dir, 3)  # 横循环
            m3 = load_vxace_map(game_dir, 4)  # 双向循环

            # scroll_type=0: (4,4) -> (0,0) 需 8 步
            r0 = find_shortest_path(m0, (4, 4), (0, 0))
            self.assertTrue(r0["reachable"])
            self.assertEqual(r0["steps"], 8)
            self.assertFalse(m0.can_step(4, 4, 6))
            self.assertFalse(m0.can_step(4, 4, 2))

            # scroll_type=1 (竖循环): y 绕 1 步 (4,4)->(4,0)，x 走 4 步 -> 共 5 步
            r1 = find_shortest_path(m1, (4, 4), (0, 0))
            self.assertTrue(r1["reachable"])
            self.assertEqual(r1["steps"], 5)
            self.assertTrue(m1.can_step(4, 4, 2))
            self.assertFalse(m1.can_step(4, 4, 6))

            # scroll_type=2 (横循环): (4,0) 向右跨边连续 2 步到 (1,0)，合并为单段中文方向
            r2 = find_shortest_path(m2, (4, 0), (1, 0))
            self.assertTrue(r2["reachable"])
            self.assertEqual(r2["steps"], 2)
            self.assertEqual(r2["path"], [[4, 0], [0, 0], [1, 0]])
            self.assertEqual(r2["vertices"], [[4, 0], [1, 0]])
            self.assertEqual(r2["segments"], [{"direction": "右", "steps": 2, "to": [1, 0]}])
            self.assertFalse(m2.can_step(4, 4, 2))

            # scroll_type=3 (双向循环): (4,4) 下绕到 (4,0) 再右绕到 (0,0)，共 2 步
            r3 = find_shortest_path(m3, (4, 4), (0, 0))
            self.assertTrue(r3["reachable"])
            self.assertEqual(r3["steps"], 2)
            self.assertEqual(r3["path"], [[4, 4], [4, 0], [0, 0]])
            self.assertEqual(r3["vertices"], [[4, 4], [4, 0], [0, 0]])
            self.assertEqual(
                r3["segments"],
                [
                    {"direction": "下", "steps": 1, "to": [4, 0]},
                    {"direction": "右", "steps": 1, "to": [0, 0]},
                ],
            )

    def test_find_shortest_path_blocked_goal_no_passthrough_and_avoid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )

            # 5x3 地图：
            # 第 0 行是狭窄走廊，(1,1) 和 (3,1) 是墙，(2,0) 放了一个同层阻挡宝箱事件
            # 下面绕路：(0,0)->(0,1)->(0,2)->(1,2)->(2,2)->(3,2)->(4,2)->(4,1)->(4,0)->(3,0)
            layers = {
                (1, 1, 0): 2,
                (2, 1, 0): 2,
                (3, 1, 0): 2,
            }
            events = {
                1: _make_event(1, "路障宝箱", 2, 0, [_make_page(priority_type=1, through=False, character_name="!Chest")]),
            }
            _write_map(data_dir, 1, width=5, height=3, default_z0=1, layers=layers, events=events)
            m = load_vxace_map(game_dir, 1)

            # 1. 原地起点即终点
            same = find_shortest_path(m, (0, 0), (0, 0))
            self.assertEqual(
                same,
                {
                    "reachable": True,
                    "start": [0, 0],
                    "goal": [0, 0],
                    "steps": 0,
                    "path": [[0, 0]],
                    "vertices": [[0, 0]],
                    "segments": [],
                },
            )

            # 2. 终点就是阻挡宝箱：allow_goal_blocked=True 可达（2 步），False 不可达
            to_chest_ok = find_shortest_path(m, (0, 0), (2, 0), allow_goal_blocked=True)
            self.assertTrue(to_chest_ok["reachable"])
            self.assertEqual(to_chest_ok["steps"], 2)
            self.assertEqual(to_chest_ok["segments"], [{"direction": "右", "steps": 2, "to": [2, 0]}])

            to_chest_no = find_shortest_path(m, (0, 0), (2, 0), allow_goal_blocked=False)
            self.assertFalse(to_chest_no["reachable"])
            self.assertIsNone(to_chest_no["steps"])
            self.assertEqual(to_chest_no["path"], [])

            # 3. 绝不可穿透 (2,0) 阻挡宝箱去往其后方的 (3,0)，必须从下方绕行 9 步！
            behind_chest = find_shortest_path(m, (0, 0), (3, 0), allow_goal_blocked=True)
            self.assertTrue(behind_chest["reachable"])
            self.assertEqual(behind_chest["steps"], 9)
            self.assertNotIn([2, 0], behind_chest["path"])
            self.assertEqual(
                behind_chest["vertices"],
                [[0, 0], [0, 2], [4, 2], [4, 0], [3, 0]],
            )
            self.assertEqual(
                [seg["direction"] for seg in behind_chest["segments"]],
                ["下", "右", "上", "左"],
            )

            # 4. 使用 avoid_coords 封掉下方走廊 (2,2) 后，(3,0) 彻底不可达
            blocked_all = find_shortest_path(m, (0, 0), (3, 0), avoid_coords={(2, 2)})
            self.assertFalse(blocked_all["reachable"])

            # 5. 越界坐标返回不可达；非法坐标类型抛 ValueError
            oob = find_shortest_path(m, (0, 0), (99, 0))
            self.assertFalse(oob["reachable"])
            with self.assertRaises(ValueError):
                find_shortest_path(m, (True, 0), (1, 0))  # type: ignore[arg-type]

    def test_analyze_map_routes_transfers_variable_transfers_and_other_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "城镇", "@flags": _pack_table_1d(_standard_flags())})],
            )
            _write_map_infos(
                data_dir,
                {
                    1: "起点村",
                    2: "北方森林",
                    3: "秘密地牢",
                    9: "孤岛神殿",
                },
            )

            # 6x5 地图：把右下角 (5,4) 用墙完全隔离，放置一个不可达传送门
            layers = {
                (4, 4, 0): 2,
                (5, 3, 0): 2,
            }
            events = {
                # 固定目标传送点（第 1 页），距 (0,0) 仅 2 步
                1: _make_event(
                    1,
                    "北门出口",
                    2,
                    0,
                    [
                        _make_page(
                            trigger=1,
                            priority_type=0,
                            commands=[_make_cmd(201, [0, 2, 10, 15, 8, 0])],
                        )
                    ],
                ),
                # 多页事件：第 1 页无传送，第 2 页有固定传送，且阻挡型 (priority_type=1)
                2: _make_event(
                    2,
                    "封印传送阵",
                    0,
                    3,
                    [
                        _make_page(trigger=0, priority_type=1, commands=[_make_cmd(101, ["", 0, 0, 2])]),
                        _make_page(
                            trigger=0,
                            priority_type=1,
                            commands=[_make_cmd(201, [0, 3, 4, 5, 2, 0])],
                        ),
                    ],
                ),
                # 变量传送事件（code==201, mode==1）
                3: _make_event(
                    3,
                    "回城水晶",
                    4,
                    0,
                    [
                        _make_page(
                            trigger=0,
                            priority_type=1,
                            character_name="!Crystal",
                            commands=[_make_cmd(201, [1, 11, 12, 13, 0, 0])],
                        )
                    ],
                ),
                # 不可达隔离区的固定传送点
                4: _make_event(
                    4,
                    "隔离传送门",
                    5,
                    4,
                    [_make_page(trigger=1, priority_type=0, commands=[_make_cmd(201, [0, 9, 1, 1, 2, 0])])],
                ),
                # 宝箱事件（增物品 + 独立开关 A + 开关/变量操作）
                5: _make_event(
                    5,
                    "红宝箱",
                    1,
                    1,
                    [
                        _make_page(
                            trigger=0,
                            priority_type=1,
                            character_name="!Chest",
                            commands=[
                                _make_cmd(126, [1, 0, 0, 3]),
                                _make_cmd(123, ["A", 0]),
                                _make_cmd(121, [10, 10, 0]),
                                _make_cmd(122, [20, 20, 1, 0, 5]),
                            ],
                        )
                    ],
                ),
                # 回复泉（code == 314）+ 公共事件（code == 117）
                6: _make_event(
                    6,
                    "回复之泉",
                    2,
                    2,
                    [
                        _make_page(
                            trigger=0,
                            priority_type=1,
                            commands=[_make_cmd(314, [0, 0]), _make_cmd(117, [7])],
                        )
                    ],
                ),
                # 自动剧情 + 火焰装饰
                7: _make_event(
                    7,
                    "开场剧情火把",
                    0,
                    1,
                    [_make_page(trigger=3, priority_type=0, character_name="!Flame", commands=[_make_cmd(101, ["", 0, 0, 2])])],
                ),
                # 纯空静态装饰事件（无指令、无特殊图元、trigger=0）应被过滤不混入 other_events
                8: _make_event(8, "空占位", 3, 3, [_make_page(trigger=0, priority_type=0, commands=[])]),
            }
            _write_map(
                data_dir,
                1,
                width=6,
                height=5,
                display_name="宁静小村",
                default_z0=1,
                layers=layers,
                events=events,
            )

            report = analyze_map_routes(game_dir, 1, (0, 0))
            # 确保 100% JSON 可序列化
            serialized = json.dumps(report, ensure_ascii=False)
            self.assertIn("北方森林", serialized)

            self.assertEqual(report["map_id"], 1)
            self.assertEqual(report["map_name"], "起点村")
            self.assertEqual(report["display_name"], "宁静小村")
            self.assertEqual((report["width"], report["height"]), (6, 5))
            self.assertEqual(report["scroll_type"], 0)
            self.assertEqual(report["start"], [0, 0])
            self.assertTrue(report["start_valid"])
            # 30 格 - 2 墙 - 1 隔离格 (5,4) - 4 阻挡事件格 (0,3),(4,0),(1,1),(2,2) = 23 可站立可达格
            self.assertEqual(report["reachable_tile_count"], 23)
            self.assertEqual(report["transfers_total"], 4)
            self.assertFalse(report["transfers_truncated"])

            # 传送出口按可达优先 + 最短步数升序排列：
            # ev1(2步) -> ev2(3步, page=2) -> ev3(4步, variable_based=True) -> ev4(不可达)
            trs = report["transfers"]
            self.assertEqual([t["event_id"] for t in trs], [1, 2, 3, 4])

            # 固定传送点校验
            self.assertFalse(trs[0]["variable_based"])
            self.assertEqual(trs[0]["target_map_id"], 2)
            self.assertEqual(trs[0]["target_map_name"], "北方森林")
            self.assertEqual((trs[0]["target_x"], trs[0]["target_y"]), (10, 15))
            self.assertTrue(trs[0]["reachable"])
            self.assertEqual(trs[0]["steps"], 2)
            self.assertEqual(trs[0]["vertices"], [[0, 0], [2, 0]])
            self.assertEqual(trs[0]["segments"], [{"direction": "右", "steps": 2, "to": [2, 0]}])

            # 第 2 页传送点 + 阻挡目标豁免可达
            self.assertEqual(trs[1]["page"], 2)
            self.assertEqual(trs[1]["target_map_name"], "秘密地牢")
            self.assertTrue(trs[1]["reachable"])
            self.assertEqual(trs[1]["steps"], 3)

            # 变量传送点标识
            self.assertTrue(trs[2]["variable_based"])
            self.assertIsNone(trs[2]["target_map_id"])
            self.assertIsNone(trs[2]["target_x"])
            self.assertIsNone(trs[2]["target_y"])
            self.assertEqual(trs[2]["target_map_id_var"], 11)
            self.assertEqual(trs[2]["target_x_var"], 12)
            self.assertEqual(trs[2]["target_y_var"], 13)
            self.assertTrue(trs[2]["reachable"])
            self.assertEqual(trs[2]["steps"], 4)

            # 不可达隔离传送点
            self.assertFalse(trs[3]["reachable"])
            self.assertIsNone(trs[3]["steps"])
            self.assertEqual(trs[3]["target_map_name"], "孤岛神殿")

            # max_transfer_routes 截断行为
            capped = analyze_map_routes(game_dir, 1, (0, 0), max_transfer_routes=2)
            self.assertEqual(capped["transfers_total"], 4)
            self.assertTrue(capped["transfers_truncated"])
            self.assertEqual(len(capped["transfers"]), 2)
            self.assertEqual([t["event_id"] for t in capped["transfers"]], [1, 2])

            # 关键非传送交互点汇总（空占位 ev8 已被过滤）
            other_ids = [ev["event_id"] for ev in report["other_events"]]
            self.assertEqual(other_ids, [7, 5, 6])
            summary = report["other_events_summary"]
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["reachable"], 3)
            self.assertEqual(summary["chest"], 1)
            self.assertEqual(summary["recovery"], 1)
            self.assertEqual(summary["autorun"], 1)
            self.assertEqual(summary["flame"], 1)
            self.assertEqual(summary["common_event"], 1)

            chest_ev = next(ev for ev in report["other_events"] if ev["event_id"] == 5)
            self.assertEqual(chest_ev["sets_switches"], [{"start_id": 10, "end_id": 10, "value": True}])
            self.assertEqual(
                chest_ev["sets_variables"],
                [{"start_id": 20, "end_id": 20, "operation": 1, "operand_type": 0, "operand": 5}],
            )
            heal_ev = next(ev for ev in report["other_events"] if ev["event_id"] == 6)
            self.assertEqual(heal_ev["common_events"], [7])

            # 指定 goal 模式直接求解单点最短路
            direct = analyze_map_routes(game_dir, 1, (0, 0), goal=(2, 2))
            self.assertEqual(direct["goal"], [2, 2])
            self.assertTrue(direct["reachable"])
            self.assertEqual(direct["steps"], 4)
            self.assertEqual(direct["route"]["steps"], 4)
            self.assertEqual(direct["route"]["goal"], [2, 2])

    def test_security_invalid_map_id_corrupt_table_and_symlink_escape_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            data_dir = game_dir / "Data"
            outside_dir = root / "outside"
            outside_dir.mkdir(parents=True, exist_ok=True)

            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )
            _write_map_infos(data_dir, {1: "主城"})
            _write_map(data_dir, 1, width=3, height=3, default_z0=1)

            # 1. 非法 map_id（非正整数 / bool / 越界 > 9999）必须被 ValueError 拒绝
            for bad_id in (0, -1, -999, 10000, 99999, True, False, "1", 1.0, None):
                with self.assertRaises(ValueError):
                    load_vxace_map(game_dir, bad_id)  # type: ignore[arg-type]

            # 2. 非法 analyze_map_routes 参数
            with self.assertRaises(ValueError):
                analyze_map_routes(game_dir, 1, (0, 0), max_transfer_routes=-1)
            with self.assertRaises(ValueError):
                analyze_map_routes(game_dir, 1, (0, 0), max_transfer_routes=True)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                analyze_map_routes(game_dir, 1, (0, 0), allow_goal_blocked=1)  # type: ignore[arg-type]

            # 3. 截断/畸形 Table 与缺失 Tileset 抛 VxAceError
            bad_map = RubyObject(
                "RPG::Map",
                {
                    "@width": 2,
                    "@height": 2,
                    "@tileset_id": 1,
                    "@scroll_type": 0,
                    "@data": RubyUserDef("Table", b"\x03\x00\x00\x00" + b"\x00" * 8),  # 长度不足 20
                    "@events": {},
                },
            )
            (data_dir / "Map002.rvdata2").write_bytes(dump_marshal(bad_map))
            with self.assertRaises(VxAceError):
                load_vxace_map(game_dir, 2)

            _write_map(data_dir, 3, width=2, height=2, tileset_id=99, default_z0=1)
            with self.assertRaises(VxAceError):
                load_vxace_map(game_dir, 3)

            _write_map(data_dir, 4, width=2, height=2, tileset_id=1, scroll_type=9, default_z0=1)
            with self.assertRaises(VxAceError):
                load_vxace_map(game_dir, 4)

            # 4. 符号链接逃逸拒绝（真实 symlink 可建时测真文件，Windows 无特权则叠加 mock 双保险）
            outside_map = outside_dir / "Map009.rvdata2"
            outside_map.write_bytes((data_dir / "Map001.rvdata2").read_bytes())

            link_map = data_dir / "Map009.rvdata2"
            created_real_symlink = False
            try:
                os.symlink(outside_map, link_map)
                created_real_symlink = True
            except OSError:
                created_real_symlink = False

            if created_real_symlink:
                with self.assertRaises(ValueError):
                    load_vxace_map(game_dir, 9)

            # 模拟 Data/Map001.rvdata2、Tilesets.rvdata2、MapInfos.rvdata2 与 Data 目录本身为 symlink
            orig_is_symlink = Path.is_symlink

            def _fake_symlink_for(target_name: str):
                def _check(self_path: Path) -> bool:
                    if self_path.name == target_name:
                        return True
                    return orig_is_symlink(self_path)

                return _check

            for target in ("Map001.rvdata2", "Tilesets.rvdata2", "MapInfos.rvdata2", "Data"):
                with patch.object(Path, "is_symlink", _fake_symlink_for(target)):
                    with self.assertRaises(ValueError, msg=f"Should reject symlink {target}"):
                        load_vxace_map(game_dir, 1)

            # 模拟 resolve() 逃出 game_dir 目录边界
            orig_resolve = Path.resolve

            def _fake_escape_resolve(self_path: Path, *args: object, **kwargs: object) -> Path:
                if self_path.name == "Map001.rvdata2":
                    return orig_resolve(outside_map)
                return orig_resolve(self_path, *args, **kwargs)  # type: ignore[arg-type]

            with patch.object(Path, "resolve", _fake_escape_resolve):
                with self.assertRaises(ValueError):
                    load_vxace_map(game_dir, 1)

    def test_over_map_multivolume_maps_mapinfos_and_symlink_rejection(self) -> None:
        from jizai_rpg.vxace import VxAceWorkspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            data_dir = game_dir / "Data"
            vol1_data = data_dir / "Map" / "Data"
            vol2_data = data_dir / "Map2" / "Data"
            vol1_data.mkdir(parents=True, exist_ok=True)
            vol2_data.mkdir(parents=True, exist_ok=True)

            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )
            _write_map_infos(data_dir, {1: "主卷村"})
            _write_map_infos(vol1_data, {435: "扩展卷一迷林", 436: "扩展卷一深处"})
            _write_map_infos(vol2_data, {1: "扩展卷二秘境"})

            # 在 Map/Data/Map435.rvdata2 放入：
            # - 卷内相对编号 436（RGSS3 多卷事件运行态自动加 +1000 -> 1436 扩展卷一深处）
            # - 显式跨卷编号 2001（不重复加偏移 -> 2001 扩展卷二秘境）
            events_1435 = {
                1: _make_event(
                    1,
                    "去深处",
                    3,
                    0,
                    [_make_page(trigger=1, priority_type=0, commands=[_make_cmd(201, [0, 436, 2, 2, 2, 0])])],
                ),
                2: _make_event(
                    2,
                    "跨卷传送",
                    0,
                    2,
                    [_make_page(trigger=1, priority_type=0, commands=[_make_cmd(201, [0, 2001, 1, 1, 2, 0])])],
                ),
            }
            _write_map(vol1_data, 435, width=4, height=3, display_name="迷林1F", default_z0=1, events=events_1435)
            _write_map(vol2_data, 1, width=3, height=3, display_name="秘境入口", default_z0=1)

            # 1. 多卷 map_id=1435 自动映射到 Data/Map/Data/Map435.rvdata2 且合并所有卷 MapInfos
            m1435 = load_vxace_map(game_dir, 1435)
            self.assertEqual(m1435.map_id, 1435)
            self.assertEqual(m1435.map_name, "扩展卷一迷林")
            self.assertEqual(m1435.display_name, "迷林1F")
            report = analyze_map_routes(game_dir, 1435, (0, 0))
            self.assertEqual(report["map_name"], "扩展卷一迷林")
            by_target = {t["target_map_id"]: t for t in report["transfers"]}
            self.assertEqual(by_target[1436]["target_map_name"], "扩展卷一深处")
            self.assertEqual(by_target[1436]["steps"], 3)
            self.assertEqual(by_target[2001]["target_map_name"], "扩展卷二秘境")
            self.assertEqual(by_target[2001]["steps"], 2)

            # 2. 第二卷 map_id=2001 自动映射到 Data/Map2/Data/Map001.rvdata2
            m2001 = load_vxace_map(game_dir, 2001)
            self.assertEqual(m2001.map_id, 2001)
            self.assertEqual(m2001.map_name, "扩展卷二秘境")

            # 3. 直接 4 位文件名 Data/Map1435.rvdata2 优先于分卷目录
            _write_map(data_dir, 1435, width=2, height=2, display_name="直装覆盖", default_z0=1)
            m_direct = load_vxace_map(game_dir, 1435)
            self.assertEqual((m_direct.width, m_direct.height), (2, 2))
            self.assertEqual(m_direct.display_name, "直装覆盖")
            (data_dir / "Map1435.rvdata2").unlink()

            # 4. VxAceWorkspace.load_database() 同步合并分卷 MapInfos（含全局 id）
            ws = VxAceWorkspace(game_dir)
            db_maps = ws.load_database()["maps"]
            self.assertEqual(db_maps[1]["name"], "主卷村")
            self.assertEqual(db_maps[1435]["name"], "扩展卷一迷林")
            self.assertEqual(db_maps[2001]["name"], "扩展卷二秘境")

            # 5. 分卷目录或文件为 symlink 时必须被拒绝
            orig_is_symlink = Path.is_symlink

            def _fake_vol_symlink(target_name: str):
                def _check(self_path: Path) -> bool:
                    if self_path.name == target_name:
                        return True
                    return orig_is_symlink(self_path)

                return _check

            for bad_name in ("Map", "Map435.rvdata2"):
                with patch.object(Path, "is_symlink", _fake_vol_symlink(bad_name)):
                    with self.assertRaises(ValueError, msg=f"Should reject over-map symlink {bad_name}"):
                        load_vxace_map(game_dir, 1435)

    def test_wall_door_pedestal_flame_and_counter_npc_interaction_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            flags = _standard_flags()
            flags[13] = 0x8F  # 不可通行且带柜台标志 (0x0F | 0x80)
            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "神殿", "@flags": _pack_table_1d(flags)})],
            )
            _write_map_infos(data_dir, {1: "神殿大厅", 2: "内殿"})

            # 7x5 地图：
            # 第 0 行全墙 (0x0F)：
            #   (1,0): 普通空墙（无事件）-> 必须始终不可达
            #   (3,0): 墙面门事件 EV001 (priority=1, trigger=1, transfer -> #2)，玩家从 (3,1) 面朝上触发
            #   (5,0): 自动执行控制器事件 EV002 (priority=0, trigger=3) -> 不可相邻交互，必须不可达
            # (3,2): 墙体台座 (0x0F) 上放多页火焰传送事件 EV003（第1页 priority=0，第2页 priority=1, trigger=0）
            # (6,3): 柜台后店主 NPC EV004 (priority=1, trigger=0)，站在普通地面 (6,3)，但被墙与柜台 (5,3) 围住：
            #   (5,2)=墙, (6,2)=墙, (5,3)=柜台(0x8F), (5,4)=墙, (6,4)=墙 -> 玩家只能站在 (4,3) 隔柜台面朝右交互！
            # (0,2): 单向上封栏杆 (flag=0x08)，其上方 (0,1) 是墙面事件 EV005 -> 从 (0,2) 面朝上受栏杆阻挡，须绕到 (1,1) 面朝左！
            layers = {
                (0, 0, 0): 2,
                (1, 0, 0): 2,
                (2, 0, 0): 2,
                (3, 0, 0): 2,
                (4, 0, 0): 2,
                (5, 0, 0): 2,
                (6, 0, 0): 2,
                (3, 2, 0): 2,
                (5, 2, 0): 2,
                (6, 2, 0): 2,
                (5, 3, 0): 13,  # 柜台 0x8F
                (5, 4, 0): 2,
                (6, 4, 0): 2,
                (0, 1, 0): 2,
                (0, 2, 0): 9,   # 仅上向封堵 0x08
            }
            events = {
                1: _make_event(
                    1,
                    "墙面传送门",
                    3,
                    0,
                    [_make_page(trigger=1, priority_type=1, commands=[_make_cmd(201, [0, 2, 5, 5, 8, 0])])],
                ),
                2: _make_event(
                    2,
                    "墙角控制器",
                    5,
                    0,
                    [_make_page(trigger=3, priority_type=0, commands=[_make_cmd(121, [1, 1, 0])])],
                ),
                3: _make_event(
                    3,
                    "台座火焰",
                    3,
                    2,
                    [
                        _make_page(trigger=0, priority_type=0, commands=[]),
                        _make_page(
                            trigger=0,
                            priority_type=1,
                            character_name="!Flame",
                            commands=[_make_cmd(201, [0, 2, 1, 1, 2, 0])],
                        ),
                    ],
                ),
                4: _make_event(
                    4,
                    "柜台店主",
                    6,
                    3,
                    [_make_page(trigger=0, priority_type=1, commands=[_make_cmd(302, [0, 1, 0, 0, False])])],
                ),
                5: _make_event(
                    5,
                    "墙面机关",
                    0,
                    1,
                    [_make_page(trigger=0, priority_type=1, commands=[_make_cmd(121, [2, 2, 0])])],
                ),
            }
            _write_map(data_dir, 1, width=7, height=5, default_z0=1, layers=layers, events=events)
            m = load_vxace_map(game_dir, 1)

            # 1. 普通无事件墙体与墙角自动执行事件必须仍为不可达
            self.assertFalse(find_shortest_path(m, (3, 4), (1, 0))["reachable"])
            self.assertFalse(find_shortest_path(m, (3, 4), (5, 0))["reachable"])

            # 2. 墙面传送门 EV001(3,0) 从 (3,4) 绕过 (3,2) 台座走到 (3,1) 面朝上触发（5 步，路径绝不含墙格 [3,0]）
            r_door = find_shortest_path(m, (3, 4), (3, 0))
            self.assertTrue(r_door["reachable"])
            self.assertEqual(r_door["steps"], 5)
            self.assertEqual(r_door["interact_mode"], "adjacent")
            self.assertEqual(r_door["interact_from"], [3, 1])
            self.assertEqual(r_door["facing"], "上")
            self.assertEqual(r_door["facing_direction"], 8)
            self.assertNotIn([3, 0], r_door["path"])
            self.assertEqual(r_door["path"][-1], [3, 1])
            # allow_goal_blocked=False 时严格不可达
            self.assertFalse(find_shortest_path(m, (3, 4), (3, 0), allow_goal_blocked=False)["reachable"])

            # 3. 已站在门前 (3,1) 时 0 步面朝上可达
            r_door_adj = find_shortest_path(m, (3, 1), (3, 0))
            self.assertTrue(r_door_adj["reachable"])
            self.assertEqual(r_door_adj["steps"], 0)
            self.assertEqual(r_door_adj["interact_from"], [3, 1])
            self.assertEqual(r_door_adj["facing"], "上")

            # 4. 多页台座火焰 EV003(3,2) 从 (3,4) 走到 (3,3) 面朝上交互（1 步）
            r_flame = find_shortest_path(m, (3, 4), (3, 2))
            self.assertTrue(r_flame["reachable"])
            self.assertEqual(r_flame["steps"], 1)
            self.assertEqual(r_flame["interact_mode"], "adjacent")
            self.assertEqual(r_flame["interact_from"], [3, 3])
            self.assertEqual(r_flame["facing"], "上")

            # 5. 柜台后店主 EV004(6,3)：隔柜台 (5,3) 从 (4,3) 面朝右交互
            self.assertTrue(m.is_counter(5, 3))
            self.assertFalse(m.is_counter(4, 3))
            r_shop = find_shortest_path(m, (3, 4), (6, 3))
            self.assertTrue(r_shop["reachable"])
            self.assertEqual(r_shop["steps"], 2)
            self.assertEqual(r_shop["interact_mode"], "counter")
            self.assertEqual(r_shop["interact_from"], [4, 3])
            self.assertEqual(r_shop["facing"], "右")
            self.assertEqual(r_shop["facing_direction"], 6)

            # 6. 单向栏杆 (0,2) 上封，不得直接从 (0,2) 隔栏杆面朝上触发 (0,1)，须绕至 (1,1) 面朝左（2 步）
            r_fence = find_shortest_path(m, (0, 2), (0, 1))
            self.assertTrue(r_fence["reachable"])
            self.assertEqual(r_fence["steps"], 2)
            self.assertEqual(r_fence["interact_from"], [1, 1])
            self.assertEqual(r_fence["facing"], "左")

            # 7. analyze_map_routes 同步输出墙面门与台座火焰的可达性与交互字段
            rep = analyze_map_routes(game_dir, 1, (3, 4))
            by_ev = {t["event_id"]: t for t in rep["transfers"]}
            self.assertTrue(by_ev[1]["reachable"])
            self.assertEqual(by_ev[1]["steps"], 5)
            self.assertEqual(by_ev[1]["interact_from"], [3, 1])
            self.assertEqual(by_ev[1]["facing"], "上")
            self.assertTrue(by_ev[3]["reachable"])
            self.assertEqual(by_ev[3]["steps"], 1)
            self.assertEqual(by_ev[3]["interact_from"], [3, 3])

            other_by_ev = {ev["event_id"]: ev for ev in rep["other_events"]}
            self.assertTrue(other_by_ev[4]["reachable"])
            self.assertEqual(other_by_ev[4]["interact_mode"], "counter")
            self.assertEqual(other_by_ev[4]["interact_from"], [4, 3])
            self.assertFalse(other_by_ev[2]["reachable"])

    def test_multivolume_cross_volume_relay_transfer_detection_and_no_false_positive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            vol1_data = data_dir / "Map" / "Data"
            vol1_data.mkdir(parents=True, exist_ok=True)

            _write_tilesets(
                data_dir,
                [None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "Base", "@flags": _pack_table_1d(_standard_flags())})],
            )
            _write_map_infos(
                data_dir,
                {
                    20: "主卷村落",
                    544: "中继事件",
                    576: "主卷圣域",
                },
            )
            _write_map_infos(
                vol1_data,
                {
                    291: "扩展卷一上层",
                    544: "中继事件",
                    791: "扩展卷一中层",
                },
            )

            # 主卷空桩图 Map544 (0 事件) 与 卷一变量中继图 Map/Data/Map544 (1 事件含变量 201 + 自传送 544)
            _write_map(data_dir, 544, width=4, height=4, default_z0=1, events={})
            _write_map(
                vol1_data,
                544,
                width=4,
                height=4,
                default_z0=1,
                events={
                    1: _make_event(
                        1,
                        "中继执行",
                        0,
                        0,
                        [
                            _make_page(
                                trigger=3,
                                commands=[
                                    _make_cmd(201, [0, 544, 0, 0, 0, 0]),
                                    _make_cmd(201, [1, 21, 53, 54, 0, 0]),
                                ],
                            )
                        ],
                    )
                },
            )
            # 正常业务地图 Map/Data/Map291（含 4 个普通事件，绝非中继桩）
            _write_map(
                vol1_data,
                291,
                width=4,
                height=4,
                default_z0=1,
                events={
                    i: _make_event(i, f"NPC{i}", i - 1, 0, [_make_page(commands=[_make_cmd(401, [f"hi {i}"])])])
                    for i in range(1, 5)
                },
            )

            # 卷一中层 Map1791：
            # EV1: VAR[57]=576 紧跟 201 -> 544 (offset=1000 -> 1544 桩图) => 识别中继目标 #576 主卷圣域
            # EV2: 正常剧情变量 VAR[99]=20 紧跟 201 -> 291 (#1291 正常地图) => 不得误标为中继
            # EV3: VAR[57]=576 后被 401 对话打断，再 201 -> 544 => 不得跨对话误绑
            _write_map(
                vol1_data,
                791,
                width=5,
                height=3,
                default_z0=1,
                events={
                    1: _make_event(
                        1,
                        "跨卷圣门",
                        2,
                        0,
                        [
                            _make_page(
                                trigger=1,
                                priority_type=0,
                                commands=[
                                    _make_cmd(121, [100, 100, 0]),
                                    _make_cmd(122, [57, 57, 0, 0, 576]),
                                    _make_cmd(201, [0, 544, 18, 54, 8, 1]),
                                ],
                            )
                        ],
                    ),
                    2: _make_event(
                        2,
                        "普通上楼门",
                        3,
                        0,
                        [
                            _make_page(
                                trigger=1,
                                priority_type=0,
                                commands=[
                                    _make_cmd(122, [99, 99, 0, 0, 20]),
                                    _make_cmd(201, [0, 291, 4, 4, 8, 0]),
                                ],
                            )
                        ],
                    ),
                    3: _make_event(
                        3,
                        "对话隔断门",
                        4,
                        0,
                        [
                            _make_page(
                                trigger=1,
                                priority_type=0,
                                commands=[
                                    _make_cmd(122, [57, 57, 0, 0, 576]),
                                    _make_cmd(401, ["中间有剧情对话"]),
                                    _make_cmd(201, [0, 544, 1, 1, 2, 0]),
                                ],
                            )
                        ],
                    ),
                },
            )

            # 主卷 Map576 反向中继回卷一 #1791（通过 0 事件桩图 #544）
            _write_map(
                data_dir,
                576,
                width=4,
                height=4,
                default_z0=1,
                events={
                    1: _make_event(
                        1,
                        "返回中层",
                        1,
                        1,
                        [
                            _make_page(
                                trigger=1,
                                priority_type=0,
                                commands=[
                                    _make_cmd(122, [57, 57, 0, 0, 1791], indent=1),
                                    _make_cmd(201, [0, 544, 15, 5, 2, 1], indent=1),
                                ],
                            )
                        ],
                    )
                },
            )

            m1791 = load_vxace_map(game_dir, 1791)
            ev1_tr = next(ev for ev in m1791.events if ev.id == 1).transfers[0]
            self.assertEqual(ev1_tr.target_map_id, 1544)
            self.assertEqual(ev1_tr.relay_var_id, 57)
            self.assertEqual(ev1_tr.relay_target_map_id, 576)
            self.assertEqual(ev1_tr.relay_target_map_name, "主卷圣域")
            self.assertEqual(ev1_tr.effective_target_map_id, 576)

            ev2_tr = next(ev for ev in m1791.events if ev.id == 2).transfers[0]
            self.assertEqual(ev2_tr.target_map_id, 1291)
            self.assertIsNone(ev2_tr.relay_var_id)
            self.assertIsNone(ev2_tr.relay_target_map_id)
            self.assertEqual(ev2_tr.effective_target_map_id, 1291)

            ev3_tr = next(ev for ev in m1791.events if ev.id == 3).transfers[0]
            self.assertIsNone(ev3_tr.relay_target_map_id)

            # analyze_map_routes 同步带出中继字段
            rep = analyze_map_routes(game_dir, 1791, (0, 0))
            tr_by_ev = {t["event_id"]: t for t in rep["transfers"]}
            self.assertEqual(tr_by_ev[1]["relay_target_map_id"], 576)
            self.assertEqual(tr_by_ev[1]["relay_target_map_name"], "主卷圣域")
            self.assertEqual(tr_by_ev[1]["relay_var_id"], 57)
            self.assertIsNone(tr_by_ev[2]["relay_target_map_id"])

            # 反向主卷 -> 卷一中继
            m576 = load_vxace_map(game_dir, 576)
            back_tr = m576.events[0].transfers[0]
            self.assertEqual(back_tr.target_map_id, 544)
            self.assertEqual(back_tr.relay_var_id, 57)
            self.assertEqual(back_tr.relay_target_map_id, 1791)
            self.assertEqual(back_tr.relay_target_map_name, "扩展卷一中层")


if __name__ == "__main__":
    unittest.main()
