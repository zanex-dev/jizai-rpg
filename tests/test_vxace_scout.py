"""洁净室单元测试：VX Ace 高速只读事件侦察与有界多跳扫描模块（`vxace_scout`）。

全部 `.rvdata2` 夹具均在 `tempfile.TemporaryDirectory()` 内离线合成，
零宿主绝对路径、零第三方依赖、零外部游戏资产、零写盘残留。
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import struct
import tempfile
import time
import unittest
from unittest.mock import patch

from jizai_rpg.marshal48 import (
    MarshalWriter,
    RubyHash,
    RubyObject,
    RubyUserDef,
    dump_marshal,
    dump_marshal_chunks,
)
import jizai_rpg.vxace_scout as vxace_scout_mod
from jizai_rpg.vxace_scout import inspect_vxace_common_events, scout_vxace_maps


def _pack_table_1d(values: list[int]) -> RubyUserDef:
    n = len(values)
    header = struct.pack("<5I", 1, n, 1, 1, n)
    body = struct.pack(f"<{n}H", *(v & 0xFFFF for v in values)) if n else b""
    return RubyUserDef("Table", header + body)


def _pack_table_3d(
    width: int,
    height: int,
    zsize: int,
    layers: dict[tuple[int, int, int], int] | None = None,
    *,
    default_z0: int = 1,
) -> RubyUserDef:
    total = width * height * zsize
    arr = [0] * total
    if default_z0 != 0 and zsize >= 1:
        for y in range(height):
            for x in range(width):
                arr[x + y * width] = default_z0
    for (x, y, z), tid in (layers or {}).items():
        arr[x + y * width + z * width * height] = tid
    header = struct.pack("<5I", 3, width, height, zsize, total)
    body = struct.pack(f"<{total}h", *arr) if total else b""
    return RubyUserDef("Table", header + body)


def _cmd(code: int, params: list[object] | None = None, indent: int = 0) -> RubyObject:
    return RubyObject(
        "RPG::EventCommand",
        {"@code": code, "@indent": indent, "@parameters": params if params is not None else []},
    )


def _page(
    *,
    trigger: int = 0,
    priority_type: int = 0,
    through: bool = False,
    character_name: str = "",
    condition: dict[str, object] | None = None,
    commands: list[RubyObject] | None = None,
) -> RubyObject:
    cmd_list = list(commands or [])
    cmd_list.append(_cmd(0, []))
    return RubyObject(
        "RPG::Event::Page",
        {
            "@condition": RubyObject("RPG::Event::Page::Condition", condition or {}),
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
            "@through": through,
            "@priority_type": priority_type,
            "@trigger": trigger,
            "@list": cmd_list,
        },
    )


def _event(ev_id: int, name: str, x: int, y: int, pages: list[RubyObject]) -> RubyObject:
    return RubyObject("RPG::Event", {"@id": ev_id, "@name": name, "@x": x, "@y": y, "@pages": pages})


def _write_tilesets(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    flags = [0x00, 0x00, 0x0F] + [0x00] * 13
    w = MarshalWriter()
    w.write_object([None, RubyObject("RPG::Tileset", {"@id": 1, "@name": "基础", "@flags": _pack_table_1d(flags)})])
    (data_dir / "Tilesets.rvdata2").write_bytes(w.to_bytes())


def _write_system(data_dir: Path, switches: dict[int, str], variables: dict[int, str]) -> None:
    max_sw = max(switches, default=0)
    max_var = max(variables, default=0)
    sw_arr: list[object] = [None] + [switches.get(i, "") for i in range(1, max_sw + 1)]
    var_arr: list[object] = [None] + [variables.get(i, "") for i in range(1, max_var + 1)]
    sys_obj = RubyObject(
        "RPG::System",
        {
            "@game_title": "洁净室侦察测试",
            "@switches": sw_arr,
            "@variables": var_arr,
            "@sounds": [],
        },
    )
    (data_dir / "System.rvdata2").write_bytes(dump_marshal(sys_obj))


def _write_items(data_dir: Path, items: dict[int, str]) -> None:
    max_id = max(items, default=0)
    arr: list[object] = [None]
    for i in range(1, max_id + 1):
        if i in items:
            arr.append(RubyObject("RPG::Item", {"@id": i, "@name": items[i]}))
        else:
            arr.append(None)
    (data_dir / "Items.rvdata2").write_bytes(dump_marshal(arr))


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
    width: int = 6,
    height: int = 6,
    display_name: str = "",
    layers: dict[tuple[int, int, int], int] | None = None,
    events: dict[int, RubyObject] | None = None,
    skip_table: bool = False,
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    table = (
        _pack_table_3d(1, 1, 1, default_z0=1)
        if skip_table
        else _pack_table_3d(width, height, 3, layers, default_z0=1)
    )
    map_obj = RubyObject(
        "RPG::Map",
        {
            "@display_name": display_name,
            "@tileset_id": 1,
            "@width": width,
            "@height": height,
            "@scroll_type": 0,
            "@data": table,
            "@events": events if events is not None else {},
        },
    )
    (data_dir / f"Map{map_id:03d}.rvdata2").write_bytes(dump_marshal(map_obj))


def _write_save(
    save_path: Path,
    *,
    switches: dict[int, bool] | None = None,
    variables: dict[int, int] | None = None,
    self_switches: dict[tuple[int, int, str], bool] | None = None,
    items: dict[int, int] | None = None,
    party_actors: list[int] | None = None,
    gold: int = 500,
) -> None:
    save_path.parent.mkdir(parents=True, exist_ok=True)
    sw_data = switches or {}
    var_data = variables or {}
    ss_data = RubyHash(
        [([mid, eid, ch], val) for (mid, eid, ch), val in (self_switches or {}).items()]
    )
    header = {"playtime_s": "01:00:00", "frame_count": 3600}
    contents = {
        "switches": RubyObject("Game_Switches", {"@data": sw_data}),
        "variables": RubyObject("Game_Variables", {"@data": var_data}),
        "self_switches": RubyObject("Game_SelfSwitches", {"@data": ss_data}),
        "party": RubyObject(
            "Game_Party",
            {"@gold": gold, "@steps": 10, "@actors": party_actors or [1], "@items": items or {}},
        ),
        "map": RubyObject("Game_Map", {"@map_id": 1}),
        "player": RubyObject("Game_Player", {"@x": 1, "@y": 1}),
        "system": RubyObject("Game_System", {}),
    }
    save_path.write_bytes(dump_marshal_chunks([header, contents]))


class TestVxAceScout(unittest.TestCase):
    """覆盖有界多跳扫描、跨卷中继跟随、语义与存档实值评估、大公共事件按需保护与安全边界。"""

    def test_multihop_bfs_relay_traversal_large_map_and_high_fanout_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            vol1_data = data_dir / "Map" / "Data"
            vol1_data.mkdir(parents=True, exist_ok=True)

            _write_tilesets(data_dir)
            _write_system(data_dir, {10: "机关开关"}, {57: "中继目标", 1143: "主线阶段"})
            _write_map_infos(data_dir, {544: "中继桩", 576: "星辰彼岸", 10: "外域1", 11: "外域2", 12: "外域3", 13: "外域4"})
            _write_map_infos(vol1_data, {287: "无尽大世界", 290: "星塔三层", 300: "星门枢纽", 544: "中继桩", 791: "星塔中层"})

            # 中继空桩与卷一变量中继桩
            _write_map(data_dir, 544, events={})
            _write_map(
                vol1_data,
                544,
                events={
                    1: _event(1, "中继", 0, 0, [_page(trigger=3, commands=[_cmd(201, [1, 21, 53, 54, 0, 0])])])
                },
            )
            # 起点 #1290 -> 通往 #1791 (中层), #1287 (超大世界 250x200=50000), #1300 (高扇出枢纽)
            _write_map(
                vol1_data,
                290,
                events={
                    1: _event(1, "去中层", 2, 1, [_page(trigger=1, commands=[_cmd(201, [0, 791, 2, 2, 2, 0])])]),
                    2: _event(2, "去大世界", 3, 1, [_page(trigger=1, commands=[_cmd(201, [0, 287, 1, 1, 2, 0])])]),
                    3: _event(3, "去枢纽", 4, 1, [_page(trigger=1, commands=[_cmd(201, [0, 300, 1, 1, 2, 0])])]),
                },
            )
            # #1791 通过跨卷中继 VAR[57]=576 + 201->544 通往主卷 #576
            _write_map(
                vol1_data,
                791,
                events={
                    7: _event(
                        7,
                        "星界之门",
                        3,
                        0,
                        [
                            _page(
                                trigger=1,
                                priority_type=1,
                                commands=[
                                    _cmd(111, [1, 1143, 0, 19, 0]),
                                    _cmd(401, ["通往星辰彼岸的古门！"]),
                                    _cmd(122, [57, 57, 0, 0, 576]),
                                    _cmd(201, [0, 544, 5, 5, 8, 1]),
                                ],
                            )
                        ],
                    )
                },
            )
            # 主卷 #576（depth=2 经中继抵达！）
            _write_map(
                data_dir,
                576,
                events={
                    9: _event(
                        9,
                        "守门星使",
                        2,
                        2,
                        [_page(trigger=0, priority_type=1, commands=[_cmd(401, ["欢迎来到星辰彼岸，旅行者。"])])],
                    )
                },
            )
            # 超大世界图 #1287（width=250, height=200 => area=50000 > 40000，即使带事件也应直接跳过不展开）
            _write_map(
                vol1_data,
                287,
                width=250,
                height=200,
                skip_table=True,
                events={
                    1: _event(1, "不应展开的出口", 1, 1, [_page(commands=[_cmd(201, [0, 10, 1, 1, 2, 0]), _cmd(401, ["星辰彼岸"])])])
                },
            )
            # 高扇出枢纽 #1300（4 个出口 > max_fanout=2，应仅记录不展开）
            _write_map(
                vol1_data,
                300,
                events={
                    i: _event(i, f"门{i}", i, 1, [_page(commands=[_cmd(201, [0, 9 + i, 1, 1, 2, 0])])])
                    for i in range(1, 5)
                },
            )
            for leaf_id in (10, 11, 12, 13):
                _write_map(data_dir, leaf_id, events={})

            res = scout_vxace_maps(
                game_dir,
                1290,
                depth=2,
                max_fanout=3,
                max_maps=20,
                queries="星辰彼岸,星使",
            )
            visited_ids = {m["map_id"] for m in res["maps"]}
            # 经中继成功触达 #576，但高扇出 #1300 下的 10..13 与超大地图 #1287 下级绝不展开
            self.assertIn(1791, visited_ids)
            self.assertIn(576, visited_ids)
            self.assertIn(1287, visited_ids)
            self.assertIn(1300, visited_ids)
            self.assertFalse(visited_ids & {10, 11, 12, 13})

            skip_by_id = {s["map_id"]: s["reason"] for s in res["skipped_maps"]}
            self.assertEqual(skip_by_id[1287], "large_map")
            self.assertEqual(skip_by_id[1300], "high_fanout")

            m576 = next(m for m in res["maps"] if m["map_id"] == 576)
            self.assertEqual(m576["depth"], 2)
            self.assertEqual(len(m576["hop_path"]), 2)
            self.assertTrue(m576["hop_path"][1]["via_relay"])
            self.assertEqual(m576["hop_path"][1]["relay_var_id"], 57)
            self.assertEqual([e["event_id"] for e in m576["events"]], [9])

            # max_maps 截断测试
            capped = scout_vxace_maps(game_dir, 1290, depth=2, max_fanout=10, max_maps=2)
            self.assertTrue(capped["truncated_by_max_maps"])
            self.assertEqual(capped["visited_maps_count"], 2)

    def test_event_semantics_query_filter_save_evaluation_and_start_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            save_dir = game_dir / "Save"
            _write_tilesets(data_dir)
            _write_system(data_dir, {10: "星核已激活", 11: "隐藏门禁"}, {1143: "主线阶段", 200: "门槛值"})
            _write_items(data_dir, {5: "星辰密钥"})
            _write_map_infos(data_dir, {1: "观测台", 2: "核心室"})

            # 6x5 地图，(3,0) 为墙体上放置的门事件，测试 depth-0 联动寻路含相邻交互
            _write_map(
                data_dir,
                1,
                width=6,
                height=5,
                layers={(3, 0, 0): 2},
                events={
                    1: _event(
                        1,
                        "星门机关",
                        3,
                        0,
                        [
                            _page(
                                trigger=0,
                                priority_type=1,
                                character_name="!StarGate",
                                condition={
                                    "@switch1_valid": True,
                                    "@switch1_id": 10,
                                    "@variable_valid": True,
                                    "@variable_id": 1143,
                                    "@variable_value": 15,
                                    "@self_switch_valid": True,
                                    "@self_switch_ch": "A",
                                    "@item_valid": True,
                                    "@item_id": 5,
                                    "@actor_valid": True,
                                    "@actor_id": 2,
                                },
                                commands=[
                                    _cmd(111, [1, 1143, 0, 19, 0]),
                                    _cmd(111, [1, 1143, 1, 200, 1]),
                                    _cmd(111, [0, 11, 1]),
                                    _cmd(111, [7, 300, 0]),
                                    _cmd(111, [12, "$game_party.gold > 0"]),
                                    _cmd(401, ["启动星门需要星辰密钥！"]),
                                    _cmd(102, [["进入核心室", "暂且离开"], 2]),
                                    _cmd(402, [0, "进入核心室"]),
                                    _cmd(117, [77]),
                                    _cmd(201, [0, 2, 1, 1, 8, 0]),
                                ],
                            )
                        ],
                    ),
                    2: _event(2, "无关路人", 1, 4, [_page(commands=[_cmd(401, ["今天天气真好。"])])]),
                },
            )
            _write_map(data_dir, 2, events={})

            # 写入旧存档与新存档 SaveBackup.rvdata2，验证 --save auto 自动选中最新存档
            old_save = save_dir / "Save01.rvdata2"
            new_save = save_dir / "SaveBackup.rvdata2"
            _write_save(old_save, switches={10: False}, variables={1143: 1})
            _write_save(
                new_save,
                switches={10: True, 11: False},
                variables={1143: 19, 200: 10},
                self_switches={(1, 1, "A"): False},
                items={5: 2},
                party_actors=[1, 2],
                gold=500,
            )
            now = time.time()
            os.utime(old_save, (now - 100, now - 100))
            os.utime(new_save, (now, now))

            res = scout_vxace_maps(
                game_dir,
                1,
                start=(3, 3),
                depth=0,
                queries="进入核心室,不存在词",
                save="auto",
            )
            self.assertEqual(res["save"]["save_name"], "SaveBackup.rvdata2")
            self.assertEqual(res["matched_events_count"], 1)

            ev1 = res["maps"][0]["events"][0]
            self.assertEqual(ev1["event_id"], 1)
            self.assertEqual(ev1["matched_keywords"], ["进入核心室"])
            self.assertIn("choice", ev1["matched_fields"])

            # 起点 (3,3) -> 墙面门 (3,0) 站在相邻 (3,1) 面朝上 2 步可达
            self.assertTrue(ev1["route"]["reachable"])
            self.assertEqual(ev1["route"]["steps"], 2)
            self.assertEqual(ev1["route"]["interact_from"], [3, 1])
            self.assertEqual(ev1["route"]["facing"], "上")

            pg = ev1["pages"][0]
            self.assertEqual(pg["choices"], ["进入核心室", "暂且离开"])
            self.assertEqual(pg["common_events"], [77])

            cond_summaries = [c["summary"] for c in pg["conditions"]]
            self.assertIn("SW[10:星核已激活]=ON (ON 满足)", cond_summaries)
            self.assertIn("VAR[1143:主线阶段]=19 (>=15 满足)", cond_summaries)
            self.assertIn("SELF[A]=OFF (ON 不满足)", cond_summaries)
            self.assertIn("ITEM[5:星辰密钥]=2 (持有 满足)", cond_summaries)
            self.assertIn("ACTOR[2] (在队 满足)", cond_summaries)

            branch_summaries = [b["summary"] for b in pg["branches"]]
            self.assertIn("VAR[1143:主线阶段]=19 (==19 满足)", branch_summaries)
            self.assertIn("VAR[1143:主线阶段]=19 (>=VAR[200:门槛值]=10 满足)", branch_summaries)
            self.assertIn("SW[11:隐藏门禁]=OFF (OFF 满足)", branch_summaries)
            self.assertIn("GOLD=500 (>=300 满足)", branch_summaries)
            self.assertTrue(any(s.startswith("SCRIPT[") for s in branch_summaries))

    def test_common_events_never_read_by_default_and_dual_id_index_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(data_dir)
            _write_system(data_dir, {25: "事件触发开关"}, {50: "计数"})
            _write_map_infos(data_dir, {1: "广场"})
            _write_map(data_dir, 1, events={1: _event(1, "路牌", 1, 1, [_page(commands=[_cmd(117, [1205])])])})
            _write_save(game_dir / "Save" / "Save01.rvdata2", switches={25: True}, variables={50: 3})

            # 1. 默认不传 common_event_ids 时，即使放着损坏的 CommonEvents.rvdata2 也绝不打开它
            ce_path = data_dir / "CommonEvents.rvdata2"
            ce_path.write_bytes(b"NOT_MARSHAL_SHOULD_NEVER_BE_READ")
            orig_read_bytes = Path.read_bytes

            def _trap_ce_read(self_p: Path) -> bytes:
                if self_p.name == "CommonEvents.rvdata2":
                    raise AssertionError("CommonEvents.rvdata2 must not be read when common_event_ids is omitted")
                return orig_read_bytes(self_p)

            with patch.object(Path, "read_bytes", _trap_ce_read):
                res_default = scout_vxace_maps(game_dir, 1, depth=0)
            self.assertEqual(res_default["common_events"], [])

            # 2. 构造合法 CommonEvents.rvdata2：
            #    - index 7: 标准 @id=7
            #    - index 1205: 超 999 Mod 风格 @id=0，真实编号为数组下标 1205
            #    - index 12: 错位 @id=88（测试按 @id 扫描回退）
            ce_arr: list[object] = [None] * 1206
            ce_arr[7] = RubyObject(
                "RPG::CommonEvent",
                {
                    "@id": 7,
                    "@name": "标准公共事件",
                    "@trigger": 2,
                    "@switch_id": 25,
                    "@list": [_cmd(401, ["标准公共事件正文"]), _cmd(0, [])],
                },
            )
            ce_arr[12] = RubyObject(
                "RPG::CommonEvent",
                {
                    "@id": 88,
                    "@name": "错位ID公共事件",
                    "@trigger": 0,
                    "@switch_id": 0,
                    "@list": [_cmd(111, [1, 50, 0, 3, 0]), _cmd(0, [])],
                },
            )
            ce_arr[1205] = RubyObject(
                "RPG::CommonEvent",
                {
                    "@id": 0,
                    "@name": "超999下标事件",
                    "@trigger": 0,
                    "@switch_id": 0,
                    "@list": [_cmd(401, ["按数组下标命中"]), _cmd(117, [7]), _cmd(0, [])],
                },
            )
            ce_path.write_bytes(dump_marshal(ce_arr))

            ces = inspect_vxace_common_events(game_dir, [7, 88, 1205, 9999], save="Save01.rvdata2")
            by_id = {c["id"]: c for c in ces}
            self.assertTrue(by_id[7]["found"])
            self.assertEqual(by_id[7]["matched_by"], "id_and_index")
            self.assertEqual(by_id[7]["trigger_switch"]["summary"], "SW[25:事件触发开关]=ON (ON 满足)")

            self.assertTrue(by_id[88]["found"])
            self.assertEqual(by_id[88]["matched_by"], "id")
            self.assertEqual(by_id[88]["array_index"], 12)
            self.assertEqual(by_id[88]["branches"][0]["summary"], "VAR[50:计数]=3 (==3 满足)")

            self.assertTrue(by_id[1205]["found"])
            self.assertEqual(by_id[1205]["matched_by"], "index")
            self.assertEqual(by_id[1205]["raw_id"], 0)
            self.assertEqual(by_id[1205]["name"], "超999下标事件")
            self.assertEqual(by_id[1205]["common_events"], [7])

            self.assertFalse(by_id[9999]["found"])

    def test_clean_room_no_jizaihou_imports_and_symlink_rejection(self) -> None:
        src_path = Path(vxace_scout_mod.__file__).resolve()
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], {"jizaihou", "ctypes"})
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[0]
                self.assertNotIn(mod, {"jizaihou", "ctypes"})

        with tempfile.TemporaryDirectory() as tmp:
            game_dir = Path(tmp)
            data_dir = game_dir / "Data"
            _write_tilesets(data_dir)
            _write_map_infos(data_dir, {1: "主图"})
            _write_map(data_dir, 1, events={})
            _write_save(game_dir / "Save" / "Save01.rvdata2")
            (data_dir / "CommonEvents.rvdata2").write_bytes(dump_marshal([None]))

            orig_is_symlink = Path.is_symlink

            def _fake_symlink(target_name: str):
                def _check(self_p: Path) -> bool:
                    if self_p.name == target_name:
                        return True
                    return orig_is_symlink(self_p)

                return _check

            with patch.object(Path, "is_symlink", _fake_symlink("Data")):
                with self.assertRaises(ValueError):
                    scout_vxace_maps(game_dir, 1)

            with patch.object(Path, "is_symlink", _fake_symlink("Save01.rvdata2")):
                with self.assertRaises(ValueError):
                    scout_vxace_maps(game_dir, 1, save="Save01.rvdata2")

            with patch.object(Path, "is_symlink", _fake_symlink("CommonEvents.rvdata2")):
                with self.assertRaises(ValueError):
                    inspect_vxace_common_events(game_dir, [1])


if __name__ == "__main__":
    unittest.main()
