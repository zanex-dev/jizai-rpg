"""洁净室单元测试：纯标准库 Ruby Marshal 4.8 引擎与 VX Ace 数据库/存档引擎。

全部测试夹具在 `tempfile.TemporaryDirectory()` 内按需合成，零本机绝对路径依赖。
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import jizai_rpg
from jizai_rpg.marshal48 import (
    MarshalError,
    MarshalReader,
    RubyHash,
    RubyObject,
    RubyRawStr,
    RubyShared,
    RubyStruct,
    RubySymbol,
    RubyUserClass,
    RubyUserDef,
    RubyUserMarshal,
    apply_byte_patches,
    build_str_patch,
    dump_marshal,
    dump_marshal_chunks,
    encode_bool,
    encode_fixnum,
    encode_marshal_long,
    node_span,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_float,
    unwrap_int,
    unwrap_str,
)
from jizai_rpg.vxace import VxAceError, VxAceWorkspace


def _build_synthetic_database(data_dir: Path) -> None:
    """在指定 `Data/` 目录合成标准 VX Ace 数据库 `.rvdata2` 夹具。"""
    data_dir.mkdir(parents=True, exist_ok=True)

    actors = [
        None,
        RubyObject(
            "RPG::Actor",
            {
                "@id": 1,
                "@name": "路卡",
                "@nickname": "见习勇者",
                "@description": "主角描述",
                "@class_id": 1,
                "@initial_level": 1,
                "@max_level": 99,
            },
        ),
        RubyObject(
            "RPG::Actor",
            {
                "@id": 2,
                "@name": "爱丽丝",
                "@nickname": "魔王十六世",
                "@description": "同伴描述",
                "@class_id": 2,
                "@initial_level": 5,
                "@max_level": 99,
            },
        ),
        RubyObject(
            "RPG::Actor",
            {
                "@id": 3,
                "@name": "索尼娅",
                "@nickname": "",  # 数据库昵称为空，清洗时应保持存档原值
                "@description": "僧侣",
                "@class_id": 3,
                "@initial_level": 3,
                "@max_level": 99,
            },
        ),
    ]
    (data_dir / "Actors.rvdata2").write_bytes(dump_marshal(actors))

    classes = [
        None,
        RubyObject("RPG::Class", {"@id": 1, "@name": "勇者"}),
        RubyObject("RPG::Class", {"@id": 2, "@name": "魔物使"}),
        RubyObject("RPG::Class", {"@id": 3, "@name": "僧侣"}),
    ]
    (data_dir / "Classes.rvdata2").write_bytes(dump_marshal(classes))

    items = [
        None,
        RubyObject("RPG::Item", {"@id": 1, "@name": "回复药草", "@description": "恢复 HP", "@price": 50}),
        RubyObject("RPG::Item", {"@id": 2, "@name": "魔力水", "@description": "恢复 MP", "@price": 120}),
        RubyObject("RPG::Item", {"@id": 5, "@name": "凤凰尾", "@description": "复活同伴", "@price": 500}),
    ]
    (data_dir / "Items.rvdata2").write_bytes(dump_marshal(items))

    weapons = [
        None,
        RubyObject("RPG::Weapon", {"@id": 1, "@name": "铁剑", "@description": "基础长剑", "@price": 200}),
        RubyObject("RPG::Weapon", {"@id": 3, "@name": "天使之刃", "@description": "圣属性名剑", "@price": 3200}),
    ]
    (data_dir / "Weapons.rvdata2").write_bytes(dump_marshal(weapons))

    armors = [
        None,
        RubyObject("RPG::Armor", {"@id": 1, "@name": "旅人披风", "@description": "轻便防具", "@price": 150}),
        RubyObject("RPG::Armor", {"@id": 2, "@name": "圣盾", "@description": "高防御盾牌", "@price": 1800}),
    ]
    (data_dir / "Armors.rvdata2").write_bytes(dump_marshal(armors))

    skills = [
        None,
        RubyObject(
            "RPG::Skill",
            {"@id": 1, "@name": "闪光斩", "@description": "光属性剑技", "@mp_cost": 10, "@tp_cost": 0},
        ),
    ]
    (data_dir / "Skills.rvdata2").write_bytes(dump_marshal(skills))

    map_infos = {
        1: RubyObject("RPG::MapInfo", {"@name": "伊利亚斯维尔", "@parent_id": 0, "@order": 1}),
        12: RubyObject("RPG::MapInfo", {"@name": "口袋魔王城", "@parent_id": 0, "@order": 2}),
    }
    (data_dir / "MapInfos.rvdata2").write_bytes(dump_marshal(map_infos))

    sounds = [
        RubyObject("RPG::SE", {"@name": "Cursor2", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Decision1", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Cancel2", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Buzzer1", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Equip1", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Save", "@volume": 80, "@pitch": 100}),
        RubyObject("RPG::SE", {"@name": "Load", "@volume": 80, "@pitch": 100}),
    ]
    system = RubyObject(
        "RPG::System",
        {
            "@game_title": "洁净室幻想录",
            "@switches": [None, "序章开始", "Boss战解锁", "隐藏门开启", "调试模式"],
            "@variables": [None, "击破数", "好感度", "章节进度", "声望值"],
            "@sounds": sounds,
        },
    )
    (data_dir / "System.rvdata2").write_bytes(dump_marshal(system))


def _build_standard_save_bytes(
    *,
    gold: int = 1200,
    map_id: int = 1,
    x: int = 10,
    y: int = 15,
    with_shared_link_names: bool = False,
    with_conflicting_link_names: bool = False,
    include_transfer_fields: bool = True,
    new_direction: int = 0,
    share_real_xy_float: bool = False,
) -> bytes:
    """合成双 chunk 标准 VX Ace 存档（Hash 背包 + Array 开关/变量 + RGSS3 预约传送字段）。"""
    header = {
        RubySymbol("playtime_s"): "03:45:12",
        RubySymbol("frame_count"): 810720,
        RubySymbol("characters"): [["Actor1", 0]],
    }

    if with_shared_link_names:
        shared_luka = RubyShared("Luka")
        actor1_name: object = shared_luka
        actor1_cached_ref: object = shared_luka
    else:
        actor1_name = "Luka"
        actor1_cached_ref = "Unused"

    if with_conflicting_link_names:
        shared_conflict = RubyShared("SharedRaw")
        actor1_name = shared_conflict
        actor2_name: object = shared_conflict
    else:
        actor2_name = "Alice"

    actor1 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 1,
            "@name": actor1_name,
            "@nickname": "Novice Hero",
            "@class_id": 1,
            "@level": 12,
            "@hp": 420,
            "@mp": 85,
            "@cached_name_ref": actor1_cached_ref,
        },
    )
    actor2 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 2,
            "@name": actor2_name,
            "@nickname": "Monster Lord",
            "@class_id": 2,
            "@level": 18,
            "@hp": 650,
            "@mp": 210,
        },
    )
    actor3 = RubyObject(
        "Game_Actor",
        {
            "@actor_id": 3,
            "@name": "Sonya",
            "@nickname": "KeepMe",
            "@class_id": 3,
            "@level": 10,
            "@hp": 310,
            "@mp": 140,
        },
    )

    if share_real_xy_float:
        shared_coord = RubyShared(float(x))
        real_x_val: object = shared_coord
        real_y_val: object = shared_coord
    else:
        real_x_val = float(x)
        real_y_val = float(y)

    player_ivars: dict[str, object] = {
        "@x": x,
        "@y": y,
        "@real_x": real_x_val,
        "@real_y": real_y_val,
        "@move_speed": 4,
        "@through": False,
    }
    if include_transfer_fields:
        player_ivars.update(
            {
                "@transferring": False,
                "@new_map_id": 0,
                "@new_x": 0,
                "@new_y": 0,
                "@new_direction": new_direction,
            }
        )

    contents = {
        RubySymbol("system"): RubyObject(
            "Game_System",
            {
                "@save_disabled": False,
                "@menu_disabled": False,
                "@encounter_disabled": False,
                "@formation_disabled": False,
                "@save_count": 7,
            },
        ),
        RubySymbol("switches"): RubyObject(
            "Game_Switches",
            {"@data": [None, True, False, None]},  # idx 3 为 NIL，idx 4+ 越界
        ),
        RubySymbol("variables"): RubyObject(
            "Game_Variables",
            {"@data": [None, 25, None, -12]},  # idx 2 为 NIL，idx 3 为负数，idx 4+ 越界
        ),
        RubySymbol("actors"): RubyObject(
            "Game_Actors",
            {"@data": [None, actor1, actor2, actor3]},
        ),
        RubySymbol("party"): RubyObject(
            "Game_Party",
            {
                "@gold": gold,
                "@steps": 321,
                "@actors": [1, 2],
                "@items": {1: 5, 2: 2},
                "@weapons": {1: 1},
                "@armors": {1: 2},
            },
        ),
        RubySymbol("map"): RubyObject(
            "Game_Map",
            {
                "@map_id": map_id,
                "@tile_table": RubyUserDef("Table", b"\x01\x00\x00\x00\x02\x00\x00\x00"),
            },
        ),
        RubySymbol("player"): RubyObject("Game_Player", player_ivars),
    }
    return dump_marshal_chunks([header, contents])


def _build_modded_item_list_save_bytes() -> bytes:
    """合成魔改扩展 VX Ace 存档（`USERCLASS Item_List` / `Item_Data{@item_number}` + Hash 开关/变量）。"""
    header = {RubySymbol("playtime_s"): "12:00:00", RubySymbol("frame_count"): 2592000}

    # 混合演示：索引定位（仅 @item_number）与显式 @item_id 定位
    items_list = RubyUserClass(
        "Item_List",
        [
            None,
            RubyObject("Item_Data", {"@item_number": 9}),  # 按下标 1
            RubyObject("Item_Data", {"@item_id": 5, "@item_number": 3}),  # 按显式 @item_id=5
            None,  # 未初始化槽位
        ],
    )
    weapons_list = RubyUserClass(
        "Item_List",
        [
            None,
            RubyObject("Item_Data", {"@id": 1, "@item_number": 2}),
        ],
    )
    armors_list = RubyUserClass(
        "Item_List",
        [
            None,
            RubyObject("Item_Data", {"@id": 2, "@item_number": 4}),
        ],
    )

    contents = {
        RubySymbol("system"): RubyObject(
            "Game_System",
            {
                "@save_disabled": False,
                "@menu_disabled": True,
                "@encounter_disabled": False,
                "@formation_disabled": False,
            },
        ),
        RubySymbol("switches"): RubyObject(
            "Game_Switches",
            {"@data": RubyHash([(1, True), (2, False)], has_default=True, default=False)},
        ),
        RubySymbol("variables"): RubyObject(
            "Game_Variables",
            {"@data": RubyHash([(1, 100), (2, -50)], has_default=True, default=0)},
        ),
        RubySymbol("actors"): RubyObject(
            "Game_Actors",
            {
                "@data": [
                    None,
                    RubyObject(
                        "Game_Actor",
                        {
                            "@actor_id": 1,
                            "@name": "路卡",
                            "@nickname": "勇者",
                            "@class_id": 1,
                            "@level": 50,
                            "@hp": 2500,
                            "@mp": 500,
                        },
                    ),
                ]
            },
        ),
        RubySymbol("party"): RubyObject(
            "Game_Party",
            {
                "@gold": 88888,
                "@steps": 9999,
                "@actors": [1],
                "@items": items_list,
                "@weapons": weapons_list,
                "@armors": armors_list,
            },
        ),
        RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 12}),
        RubySymbol("player"): RubyObject(
            "Game_Player",
            {
                "@x": 5,
                "@y": 7,
                "@move_speed": 5,
                "@through": True,
                "@transferring": False,
                "@new_map_id": 0,
                "@new_x": 0,
                "@new_y": 0,
                "@new_direction": 0,
            },
        ),
    }
    return dump_marshal_chunks([header, contents])


class TestMarshal48(unittest.TestCase):
    def test_package_exports_version_and_core_symbols(self) -> None:
        self.assertEqual(jizai_rpg.__version__, "0.1.0")
        self.assertIs(jizai_rpg.MarshalReader, MarshalReader)
        self.assertIs(jizai_rpg.VxAceWorkspace, VxAceWorkspace)

    def test_encode_and_decode_marshal_long_full_signed_range(self) -> None:
        test_values = (
            list(range(-300, 301))
            + [
                -0x80000000,
                -0x1000001,
                -0x1000000,
                -0x10001,
                -0x10000,
                -0x101,
                -0x100,
                -124,
                -123,
                122,
                123,
                0xFF,
                0x100,
                0xFFFF,
                0x10000,
                0xFFFFFF,
                0x1000000,
                0x7FFFFFFF,
            ]
        )
        for val in test_values:
            encoded = encode_marshal_long(val)
            reader = MarshalReader(b"\x04\x08" + encoded)
            decoded = reader.read_long()
            self.assertEqual(decoded, val, f"Roundtrip failed for {val}")
            self.assertEqual(reader.pos, 2 + len(encoded), f"Byte length mismatch for {val}")

        # 超范围与非整数必须拒绝
        for bad in (True, False, -0x80000001, 0x80000000, "123"):
            with self.assertRaises(MarshalError):
                encode_marshal_long(bad)  # type: ignore[arg-type]

    def test_parse_all_types_spans_and_links(self) -> None:
        shared_text = RubyShared("共享标题")
        payload = dump_marshal(
            {
                RubySymbol("nil"): None,
                RubySymbol("bools"): [True, False],
                RubySymbol("ints"): [0, 42, -99999],
                RubySymbol("float"): 12.5,
                RubySymbol("str"): shared_text,
                RubySymbol("str_link"): shared_text,
                RubySymbol("raw_str"): RubyRawStr(b"ASCII_ONLY"),
                RubySymbol("userclass"): RubyUserClass("Item_List", [1, 2]),
                RubySymbol("userdef"): RubyUserDef("Color", b"\x00\x01\x02\x03"),
                RubySymbol("usermarshal"): RubyUserMarshal("CustomPack", [7, 8]),
                RubySymbol("struct"): RubyStruct("Point", {"x": 3, "y": -4}),
                RubySymbol("hash_def"): RubyHash([(1, True)], has_default=True, default=False),
            }
        )
        chunks = parse_all_chunks(payload)
        self.assertEqual(len(chunks), 1)
        base_off, root, sr = chunks[0]
        self.assertEqual(base_off, 0)
        self.assertEqual(root[0], "HASH")

        kv = {k[1]: v for k, v in root[1]}
        self.assertEqual(kv["nil"][0], "NIL")
        self.assertEqual(unwrap_bool(kv["bools"][1][0]), True)
        self.assertEqual(unwrap_bool(kv["bools"][1][1]), False)
        self.assertEqual([unwrap_int(x) for x in kv["ints"][1]], [0, 42, -99999])
        self.assertAlmostEqual(unwrap_float(kv["float"]) or 0.0, 12.5)

        # LINK 解析保留外层 IVAR 编码包装
        self.assertEqual(kv["str_link"][0], "LINK")
        self.assertEqual(unwrap_str(kv["str_link"], sr)[0], "共享标题")
        resolved_link = resolve_link(kv["str_link"], sr)
        self.assertEqual(resolved_link[0], "IVAR")
        self.assertEqual(resolved_link[1][0], "STR")
        self.assertEqual(unwrap_bool(resolved_link[2]["E"]), True)

        # 精确字节区间验证
        int_node = kv["ints"][1][2]
        s, e = node_span(int_node)
        self.assertEqual(payload[s:e], encode_fixnum(-99999))
        bool_node = kv["bools"][1][0]
        bs, be = node_span(bool_node)
        self.assertEqual(payload[bs:be], encode_bool(True))

        # 其他复合类型均正确解出
        self.assertEqual(kv["userclass"][0], "USERCLASS")
        self.assertEqual(kv["userclass"][1], "Item_List")
        self.assertEqual(kv["userdef"][0], "USERDEF")
        self.assertEqual(kv["userdef"][2], b"\x00\x01\x02\x03")
        self.assertEqual(kv["usermarshal"][0], "USERMARSHAL")
        self.assertEqual(kv["struct"][0], "STRUCT")
        self.assertEqual(unwrap_int(kv["struct"][2]["y"]), -4)
        self.assertTrue(kv["hash_def"][7])  # has_default
        self.assertEqual(unwrap_bool(kv["hash_def"][8]), False)

    def test_apply_byte_patches_and_bare_str_utf8_upgrade(self) -> None:
        raw = dump_marshal(
            RubyObject(
                "Sample",
                {
                    "@utf8": "已有中文",  # 让符号表预先注册 :E
                    "@ascii_bare": RubyRawStr(b"OldAscii"),
                    "@flag": False,
                    "@score": -5,
                },
            )
        )
        chunks = parse_all_chunks(raw)
        _, root, sr = chunks[0]
        ivs = root[2]

        p_str = build_str_patch(0, ivs["@ascii_bare"], sr, "新中文标题")
        assert p_str is not None
        fs, fe = node_span(ivs["@flag"])
        ss, se = node_span(ivs["@score"])
        patches = [
            p_str,
            (fs, fe, encode_bool(True)),
            (ss, se, encode_fixnum(123456)),
            # 故意加入一份完全相同的重复补丁测试自动幂等去重
            (fs, fe, encode_bool(True)),
        ]

        patched = apply_byte_patches(raw, patches, verify=True, orig_chunks=chunks)
        new_chunks = parse_all_chunks(patched)
        _, new_root, new_sr = new_chunks[0]
        self.assertEqual(len(new_sr.objects), len(sr.objects))
        self.assertEqual(len(new_sr.symbols), len(sr.symbols))
        self.assertEqual(unwrap_str(new_root[2]["@ascii_bare"], new_sr)[0], "新中文标题")
        self.assertEqual(new_root[2]["@ascii_bare"][0], "IVAR")  # 裸 STR 已无损升级为 UTF-8 IVAR
        self.assertEqual(unwrap_bool(new_root[2]["@flag"]), True)
        self.assertEqual(unwrap_int(new_root[2]["@score"]), 123456)

        # 验证 IVAR(STR, {'E': False}) 写入非 ASCII 时同步翻转为 {'E': True}
        ivar_false_raw = b'\x04\x08I"\x08abc\x06:\x06EF'
        c_false = parse_all_chunks(ivar_false_raw)
        p_flip = build_str_patch(0, c_false[0][1], c_false[0][2], "中文")
        assert p_flip is not None
        flipped = apply_byte_patches(ivar_false_raw, [p_flip], verify=True, orig_chunks=c_false)
        c_after = parse_all_chunks(flipped)
        self.assertEqual(unwrap_str(c_after[0][1], c_after[0][2])[0], "中文")
        self.assertEqual(unwrap_bool(c_after[0][1][2]["E"]), True)

    def test_apply_byte_patches_rejects_overlap_conflict_and_corrupted_counts(self) -> None:
        raw = dump_marshal(["alpha", "beta"])
        chunks = parse_all_chunks(raw)
        _, root, _ = chunks[0]
        s0, e0 = node_span(root[1][0])

        # 重叠区间拒绝
        with self.assertRaises(MarshalError):
            apply_byte_patches(raw, [(s0, e0, b"0"), (s0 + 1, e0, b"0")])

        # 相同区间不同内容冲突拒绝
        with self.assertRaises(MarshalError):
            apply_byte_patches(raw, [(s0, e0, b"T"), (s0, e0, b"F")])

        # 把占对象表槽位的 STR 替换为不占槽位的 NIL -> objects 计数减少，应被校验拦截！
        with self.assertRaises(MarshalError):
            apply_byte_patches(raw, [(s0, e0, b"0")], verify=True, orig_chunks=chunks)

        # 空流或坏头拒绝
        with self.assertRaises(MarshalError):
            parse_all_chunks(b"")
        with self.assertRaises(MarshalError):
            parse_all_chunks(b"\x04\x07\x00")

    def test_link_preserves_ivar_userclass_extended_and_cycles(self) -> None:
        """[P0-2] LINK 解析保留 IVAR 编码、USERCLASS 子类名、EXTENDED 模块名且不破坏循环与 span。"""
        # 1. 手工合成带 Shift_JIS IVAR、USERCLASS、EXTENDED 以及通过 LINK 引用的字节流
        sjis_bytes = "勇者".encode("shift_jis")
        enc_bytes = b"Shift_JIS"
        # [ I"<sjis>" :encoding "Shift_JIS", @1, C:Item_List[i1], @3, e:MyMod[i2], @4 ]
        raw = (
            b"\x04\x08"
            + b"[" + encode_marshal_long(6)
            + b'I"' + encode_marshal_long(len(sjis_bytes)) + sjis_bytes
            + encode_marshal_long(1)
            + b":" + encode_marshal_long(8) + b"encoding"
            + b'"' + encode_marshal_long(len(enc_bytes)) + enc_bytes
            + b"@" + encode_marshal_long(1)  # LINK -> IVAR(STR, Shift_JIS)
            + b"C:" + encode_marshal_long(9) + b"Item_List[" + encode_marshal_long(1) + encode_fixnum(1)
            + b"@" + encode_marshal_long(3)  # LINK -> USERCLASS(Item_List, ARRAY)
            + b"e:" + encode_marshal_long(5) + b"MyMod[" + encode_marshal_long(1) + encode_fixnum(2)
            + b"@" + encode_marshal_long(4)  # LINK -> EXTENDED(MyMod, ARRAY)
        )
        _, root, sr = parse_all_chunks(raw)[0]
        arr = root[1]

        # LINK -> Shift_JIS IVAR 保留编码，unwrap_str 正确按 Shift_JIS 解码而非 UTF-8 乱码
        linked_str = resolve_link(arr[1], sr)
        self.assertEqual(linked_str[0], "IVAR")
        self.assertEqual(unwrap_str(arr[1], sr)[0], "勇者")
        self.assertEqual(sr.find_object_slot(arr[0]), 1)
        self.assertEqual(sr.find_object_slot(arr[1]), 1)
        self.assertEqual(sr.object_use_count(1), 2)

        # LINK -> USERCLASS 保留子类名 Item_List
        linked_ucls = resolve_link(arr[3], sr)
        self.assertEqual(linked_ucls[0], "USERCLASS")
        self.assertEqual(linked_ucls[1], "Item_List")
        self.assertEqual(unwrap_int(linked_ucls[2][1][0]), 1)

        # LINK -> EXTENDED 保留模块名 MyMod
        linked_ext = resolve_link(arr[5], sr)
        self.assertEqual(linked_ext[0], "EXTENDED")
        self.assertEqual(linked_ext[1], "MyMod")
        self.assertEqual(unwrap_int(linked_ext[2][1][0]), 2)

        # 2. 自引用循环 USERCLASS([@0]) 保留子类名与 span，不死循环
        cyclic_ucls = (
            b"\x04\x08"
            + b"C:" + encode_marshal_long(7) + b"SelfArr"
            + b"[" + encode_marshal_long(1) + b"@" + encode_marshal_long(0)
        )
        _, cyc_root, cyc_sr = parse_all_chunks(cyclic_ucls)[0]
        self.assertEqual(cyc_root[0], "USERCLASS")
        self.assertEqual(node_span(cyc_root), (2, len(cyclic_ucls)))
        self.assertIs(resolve_link(cyc_root[2][1][0], cyc_sr), cyc_root)

        # 3. IVAR 包装不占对象表槽位的 SYM 不得污染其后 ivar 值的槽位
        ivar_sym_raw = (
            b"\x04\x08"
            + b"[" + encode_marshal_long(2)
            + b"I:" + encode_marshal_long(3) + b"foo" + encode_marshal_long(1)
            + b":" + encode_marshal_long(8) + b"encoding"
            + b'"' + encode_marshal_long(5) + b"UTF-8"
            + b"@" + encode_marshal_long(1)
        )
        _, sym_root, sym_sr = parse_all_chunks(ivar_sym_raw)[0]
        self.assertEqual(unwrap_str(sym_root[1][1], sym_sr)[0], "UTF-8")

    def test_build_str_patch_encoding_and_bare_str_guards(self) -> None:
        """[P0-2] 验证 :encoding 无损保编码、独享升级 UTF-8、共享拒绝，以及裸 STR 非 ASCII 防炸弹拒绝。"""
        # 1. 带 :encoding => "Shift_JIS" 且独享编码串
        sjis_old = "勇者".encode("shift_jis")
        enc_sjis = b"Shift_JIS"
        raw_sjis = (
            b"\x04\x08"
            + b'I"' + encode_marshal_long(len(sjis_old)) + sjis_old
            + encode_marshal_long(1)
            + b":" + encode_marshal_long(8) + b"encoding"
            + b'"' + encode_marshal_long(len(enc_sjis)) + enc_sjis
        )
        chunks_sjis = parse_all_chunks(raw_sjis)
        _, node_sjis, sr_sjis = chunks_sjis[0]
        self.assertEqual(unwrap_str(node_sjis, sr_sjis)[0], "勇者")

        # 1a. 新文本可用 Shift_JIS 无损表示 -> 保持 Shift_JIS 写回
        p_keep = build_str_patch(0, node_sjis, sr_sjis, "魔王")
        assert p_keep is not None
        patched_keep = apply_byte_patches(raw_sjis, [p_keep], verify=True, orig_chunks=chunks_sjis)
        _, after_keep, sr_keep = parse_all_chunks(patched_keep)[0]
        self.assertEqual(unwrap_str(after_keep, sr_keep)[0], "魔王")
        self.assertEqual(unwrap_str(after_keep[2]["encoding"], sr_keep)[0], "Shift_JIS")
        self.assertEqual(after_keep[1][1], "魔王".encode("shift_jis"))

        # 1b. 新文本（如 "路卡" 中的 "卡"）无法用 Shift_JIS 表示，且 :encoding 无外部共享 -> 升级为 UTF-8
        p_up = build_str_patch(0, node_sjis, sr_sjis, "路卡")
        assert p_up is not None
        patched_up = apply_byte_patches(raw_sjis, [p_up], verify=True, orig_chunks=chunks_sjis)
        _, after_up, sr_up = parse_all_chunks(patched_up)[0]
        self.assertEqual(unwrap_str(after_up, sr_up)[0], "路卡")
        self.assertEqual(unwrap_str(after_up[2]["encoding"], sr_up)[0], "UTF-8")
        self.assertEqual(after_up[1][1], "路卡".encode("utf-8"))

        # 1c. Windows-31J 与 GBK 同样支持无损保编码
        gbk_old = "路卡".encode("gbk")
        enc_gbk = b"GBK"
        raw_gbk = (
            b"\x04\x08"
            + b'I"' + encode_marshal_long(len(gbk_old)) + gbk_old
            + encode_marshal_long(1)
            + b":" + encode_marshal_long(8) + b"encoding"
            + b'"' + encode_marshal_long(len(enc_gbk)) + enc_gbk
        )
        chunks_gbk = parse_all_chunks(raw_gbk)
        p_gbk = build_str_patch(0, chunks_gbk[0][1], chunks_gbk[0][2], "爱丽丝")
        assert p_gbk is not None
        patched_gbk = apply_byte_patches(raw_gbk, [p_gbk], verify=True, orig_chunks=chunks_gbk)
        _, after_gbk, sr_gbk = parse_all_chunks(patched_gbk)[0]
        self.assertEqual(unwrap_str(after_gbk, sr_gbk)[0], "爱丽丝")
        self.assertEqual(unwrap_str(after_gbk[2]["encoding"], sr_gbk)[0], "GBK")

        # 2. 两个 Shift_JIS 字符串共享同一个 :encoding 串对象 -> 无法用 Shift_JIS 表示时必须拒绝升级！
        sjis_b = "魔王".encode("shift_jis")
        raw_shared_enc = (
            b"\x04\x08"
            + b"[" + encode_marshal_long(2)
            + b'I"' + encode_marshal_long(len(sjis_old)) + sjis_old
            + encode_marshal_long(1)
            + b":" + encode_marshal_long(8) + b"encoding"
            + b'"' + encode_marshal_long(len(enc_sjis)) + enc_sjis
            + b'I"' + encode_marshal_long(len(sjis_b)) + sjis_b
            + encode_marshal_long(1)
            + b";" + encode_marshal_long(0)  # ;encoding
            + b"@" + encode_marshal_long(2)  # LINK -> 共享的 "Shift_JIS"
        )
        chunks_sh = parse_all_chunks(raw_shared_enc)
        _, root_sh, sr_sh = chunks_sh[0]
        # 经 LINK 共享的 :encoding 解码第二项必须正常
        self.assertEqual(unwrap_str(root_sh[1][1], sr_sh)[0], "魔王")
        # 写回 Shift_JIS 可表示字符允许通过
        p_sh_ok = build_str_patch(0, root_sh[1][1], sr_sh, "魔法")
        assert p_sh_ok is not None
        patched_sh_ok = apply_byte_patches(raw_shared_enc, [p_sh_ok], verify=True, orig_chunks=chunks_sh)
        self.assertEqual(unwrap_str(parse_all_chunks(patched_sh_ok)[0][1][1][1], parse_all_chunks(patched_sh_ok)[0][2])[0], "魔法")
        # 写回无法用 Shift_JIS 表示的简体字：定义处与 LINK 引用处均必须抛 MarshalError 拒绝
        with self.assertRaises(MarshalError):
            build_str_patch(0, root_sh[1][0], sr_sh, "路卡")
        with self.assertRaises(MarshalError):
            build_str_patch(0, root_sh[1][1], sr_sh, "路卡")

        # 3. 裸 STR 无法合法升级 UTF-8（未定义 :E 或经 LINK 访问）且写入非 ASCII -> 抛 MarshalError 拒绝
        raw_bare_no_e = dump_marshal(RubyRawStr(b"AsciiOnly"))
        _, bare_root, bare_sr = parse_all_chunks(raw_bare_no_e)[0]
        with self.assertRaises(MarshalError):
            build_str_patch(0, bare_root, bare_sr, "中文禁止乱码")
        # 裸 STR 写纯 ASCII 合法
        p_ascii = build_str_patch(0, bare_root, bare_sr, "NewAscii")
        assert p_ascii is not None
        self.assertEqual(
            unwrap_str(parse_all_chunks(apply_byte_patches(raw_bare_no_e, [p_ascii]))[0][1])[0],
            "NewAscii",
        )

        # 即使此前已有 :E，经由 LINK 访问裸 STR 写入非 ASCII 也必须拒绝
        shared_bare = RubyShared(RubyRawStr(b"RawLink"))
        raw_bare_via_link = dump_marshal(["已有UTF8注册E", shared_bare, shared_bare])
        _, blink_root, blink_sr = parse_all_chunks(raw_bare_via_link)[0]
        self.assertEqual(blink_root[1][2][0], "LINK")
        with self.assertRaises(MarshalError):
            build_str_patch(0, blink_root[1][2], blink_sr, "非ASCII拒绝")


class TestVxAceWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.game_dir = Path(self._tmp.name) / "TestGame"
        self.data_dir = self.game_dir / "Data"
        self.save_dir = self.game_dir / "Save"
        self.save_dir.mkdir(parents=True, exist_ok=True)
        _build_synthetic_database(self.data_dir)
        (self.save_dir / "Save01.rvdata2").write_bytes(_build_standard_save_bytes())
        (self.save_dir / "Save02.rvdata2").write_bytes(_build_modded_item_list_save_bytes())
        self.ws = VxAceWorkspace(self.game_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_shared_item_data_rejected(self):
        item = RubyShared(RubyObject("Item_Data", {"@item_number": 4}))
        party = RubyObject("Game_Party", {"@items": RubyUserClass("Item_List", [None, item, item])})
        raw = dump_marshal({RubySymbol("party"): party})
        path = self.save_dir / "Save01.rvdata2"
        path.write_bytes(raw)
        with self.assertRaisesRegex(VxAceError, "shared"):
            self.ws.mutate_save(path.name, {"inventory": [{"kind": "items", "item_id": 1, "count": 7}]})
        self.assertEqual(path.read_bytes(), raw)

    def test_shared_variable_container_rejected(self):
        for data in ([None, 5], {1: 5}):
            shared = RubyShared(data)
            raw = dump_marshal({RubySymbol("variables"): RubyObject("Game_Variables", {"@data": shared}),
                                RubySymbol("other"): shared})
            path = self.save_dir / "Save01.rvdata2"
            path.write_bytes(raw)
            with self.assertRaisesRegex(VxAceError, "shared"):
                self.ws.mutate_save(path.name, {"variables": {1: 9}})
            self.assertEqual(path.read_bytes(), raw)

    def test_shared_actor_holder_and_data_rejected(self):
        actor = RubyObject("Game_Actor", {"@actor_id": 1, "@hp": 50})
        path = self.save_dir / "Save01.rvdata2"
        for container in ([None, actor], {1: actor}):
            for share_holder in (True, False):
                with self.subTest(container=type(container).__name__, holder=share_holder):
                    data = RubyShared(container)
                    holder = RubyShared(RubyObject("Game_Actors", {"@data": data}))
                    raw = dump_marshal({RubySymbol("actors"): holder,
                                        RubySymbol("cache"): holder if share_holder else data})
                    path.write_bytes(raw)
                    with self.assertRaisesRegex(VxAceError, "shared"):
                        self.ws.mutate_save(path.name, {"actors": [{"actor_id": 1, "hp": 77}]})
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertEqual(self.ws.list_backups(), [])

    def test_actor_write_cannot_fall_back_to_unrelated_object_table_entry(self):
        actor = RubyObject("Game_Actor", {"@actor_id": 1, "@hp": 50})
        path = self.save_dir / "Save01.rvdata2"
        raw = dump_marshal({RubySymbol("actors"): RubyObject("Game_Actors", {"@data": []}),
                            RubySymbol("cache"): actor})
        path.write_bytes(raw)
        self.assertEqual(self.ws.inspect_save(path.name)["actors"][0]["hp"], 50)
        with self.assertRaises(VxAceError):
            self.ws.mutate_save(path.name, {"actors": [{"actor_id": 1, "hp": 77}]})
        self.assertEqual(path.read_bytes(), raw)

    def test_restore_batch_preflight_and_compensation(self):
        from jizai_rpg.vxace import _atomic_write_bytes
        files = [self.save_dir / f"Save0{i}.rvdata2" for i in (1, 2)]
        original = [p.read_bytes() for p in files]
        paths = [Path(self.ws.mutate_save(p.name, {"gold": 76543})["backup_path"])
                 .resolve().relative_to(self.ws.game_dir).as_posix() for p in files]
        changed = [p.read_bytes() for p in files]
        for invalid in ([], [paths[0], paths[0]], [paths[0], "../bad"]):
            with self.assertRaises(ValueError):
                self.ws.restore_backups(invalid)
        (self.game_dir / paths[1]).write_bytes(b"bad")
        with self.assertRaises(MarshalError):
            self.ws.restore_backups(paths)
        self.assertEqual([p.read_bytes() for p in files], changed)
        self.assertEqual(len(self.ws.list_backups()), 2)
        (self.game_dir / paths[1]).write_bytes(original[1])
        self.assertFalse(self.ws.restore_backups(paths, dry_run=True)["restored"])
        self.assertEqual(len(self.ws.list_backups()), 2)

        def fail_second(path, data):
            self.assertEqual(len(self.ws.list_backups()), 4)
            if Path(path).resolve() == files[1].resolve():
                raise OSError("locked")
            _atomic_write_bytes(path, data)

        with patch("jizai_rpg.vxace._atomic_write_bytes", side_effect=fail_second):
            result = self.ws.restore_backups(paths)
        self.assertFalse(result["ok"])
        self.assertTrue(result["rolled_back"])
        self.assertFalse(result["partial"])
        self.assertEqual(result["failed_path"], paths[1])
        self.assertEqual([p.read_bytes() for p in files], changed)
        self.assertTrue(self.ws.restore_backups(paths)["restored"])
        self.assertEqual([p.read_bytes() for p in files], original)

    def test_shared_actor_level_hash_rejected(self):
        level = RubyShared({RubySymbol("base"): 2})
        actor = RubyObject("Game_Actor", {"@actor_id": 1, "@level": level, "@other": level})
        raw = dump_marshal({RubySymbol("actors"): RubyObject("Game_Actors", {"@data": [None, actor]})})
        path = self.save_dir / "Save01.rvdata2"
        path.write_bytes(raw)
        with self.assertRaisesRegex(VxAceError, "shared"):
            self.ws.mutate_save(path.name, {"actors": [{"actor_id": 1, "level": 9}]})
        self.assertEqual(path.read_bytes(), raw)

    def test_shared_sound_object_rejected(self):
        se = RubyShared(RubyObject("RPG::SE", {"@name": "Click", "@volume": 80}))
        raw = dump_marshal(RubyObject("RPG::System", {"@sounds": [se, se]}))
        path = self.data_dir / "System.rvdata2"
        path.write_bytes(raw)
        with self.assertRaisesRegex(VxAceError, "shared"):
            self.ws.mutate_system_sounds([{"index": 1, "volume": 30}])
        self.assertEqual(path.read_bytes(), raw)

    def test_backup_order_ignores_source_mtime(self):
        import os
        self.ws.mutate_save("Save01.rvdata2", {"gold": 123456})
        os.utime(self.save_dir / "Save02.rvdata2", (1000000000, 1000000000))
        self.ws.mutate_save("Save02.rvdata2", {"gold": 123457})
        self.assertEqual(self.ws.list_backups()[0]["target_name"], "Save02.rvdata2")

    def test_diff_pending_destination_only(self):
        for i in (1, 2):
            name = f"Save0{i}.rvdata2"
            (self.save_dir / name).write_bytes(_build_standard_save_bytes(map_id=1, x=3, y=4))
            self.ws.mutate_save(name, {"teleport": {"map_id": 12, "x": i, "y": 9}})
        diff = self.ws.diff_saves("Save01.rvdata2", "Save02.rvdata2")
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["current_location"]["before"]["map_id"], 1)
        self.assertEqual(diff["current_location"]["after"]["x"], 3)
        self.assertEqual(diff["pending_transfer"]["before"]["x"], 1)
        self.assertEqual(diff["pending_transfer"]["after"]["x"], 2)
        self.assertEqual(diff["player"], {})

    def test_sounds_cache_only_and_partial_failure(self):
        from jizai_rpg.vxace import _atomic_write_bytes
        dx = self.data_dir / "DataEx.rvdata2"
        se = RubyObject("RPG::SE", {"@name": "Click", "@volume": 80})
        raw = dump_marshal({RubySymbol("system"): RubyObject("RPG::System", {"@sounds": [se]})})
        dx.write_bytes(raw)
        ops = [{"index": 0, "mute": True}]

        def fail_cache(path, data):
            if Path(path).resolve() == dx.resolve():
                raise OSError("disk full")
            _atomic_write_bytes(path, data)

        with patch("jizai_rpg.vxace._atomic_write_bytes", side_effect=fail_cache):
            partial = self.ws.mutate_system_sounds(ops)
        self.assertTrue(partial["partial"] and partial["applied"])
        self.assertEqual(partial["dataex_sync"]["action"], "failed")
        self.assertTrue(Path(partial["backup_path"]).is_file())
        self.assertEqual(dx.read_bytes(), raw)
        self.assertTrue(self.ws.mutate_system_sounds(ops, dry_run=True)["changed"])
        result = self.ws.mutate_system_sounds(ops)
        self.assertTrue(result["changed"] and result["applied"])
        self.assertEqual(Path(result["backup_path"]).name, dx.name)
        self.assertNotEqual(dx.read_bytes(), raw)

    def test_summary_and_load_database(self) -> None:
        info = self.ws.summary()
        self.assertTrue(info["valid"])
        self.assertFalse(info["save_in_root"])
        self.assertEqual(info["game_title"], "洁净室幻想录")
        self.assertEqual(info["save_count"], 2)
        self.assertEqual([s["name"] for s in info["saves"]], ["Save01.rvdata2", "Save02.rvdata2"])
        self.assertEqual(info["saves"][0]["playtime_s"], "03:45:12")
        self.assertEqual(info["saves"][0]["frame_count"], 810720)

        db = self.ws.load_database()
        self.assertEqual(db["actors"][1]["name"], "路卡")
        self.assertEqual(db["actors"][2]["nickname"], "魔王十六世")
        self.assertEqual(db["classes"][1]["name"], "勇者")
        self.assertEqual(db["items"][5]["name"], "凤凰尾")
        self.assertEqual(db["weapons"][3]["name"], "天使之刃")
        self.assertEqual(db["armors"][2]["name"], "圣盾")
        self.assertEqual(db["skills"][1]["name"], "闪光斩")
        self.assertEqual(db["maps"][12]["name"], "口袋魔王城")
        self.assertEqual(db["switches"][2], "Boss战解锁")
        self.assertEqual(db["variables"][3], "章节进度")
        self.assertEqual(len(db["sounds"]), 7)

    def test_inspect_and_query_both_standard_and_modded_saves(self) -> None:
        s1 = self.ws.inspect_save("Save01.rvdata2")
        self.assertEqual(s1["gold"], 1200)
        self.assertEqual(s1["map_id"], 1)
        self.assertEqual(s1["map_name"], "伊利亚斯维尔")
        self.assertEqual(s1["player"], {"x": 10, "y": 15, "move_speed": 4, "through": False})
        self.assertEqual(s1["inventory"]["formats"]["items"], "hash")
        self.assertEqual(
            s1["inventory"]["items"],
            [
                {"id": 1, "name": "回复药草", "count": 5},
                {"id": 2, "name": "魔力水", "count": 2},
            ],
        )

        s2 = self.ws.inspect_save("Save02.rvdata2")
        self.assertEqual(s2["gold"], 88888)
        self.assertEqual(s2["map_name"], "口袋魔王城")
        self.assertEqual(s2["inventory"]["formats"]["items"], "item_list")
        self.assertEqual(
            s2["inventory"]["items"],
            [
                {"id": 1, "name": "回复药草", "count": 9},
                {"id": 5, "name": "凤凰尾", "count": 3},
            ],
        )
        self.assertEqual(s2["switches"]["storage"], "hash")
        self.assertEqual(s2["variables"]["storage"], "hash")

        # 分页与过滤查询
        sw_on = self.ws.query_switches("Save01.rvdata2", only_on=True)
        self.assertEqual(sw_on["total_matched"], 1)
        self.assertEqual(sw_on["items"][0]["id"], 1)
        self.assertEqual(sw_on["items"][0]["name"], "序章开始")

        sw_search = self.ws.query_switches("Save01.rvdata2", query="boss")
        self.assertEqual([x["id"] for x in sw_search["items"]], [2])

        var_nz = self.ws.query_variables("Save01.rvdata2", non_zero=True, offset=0, limit=1)
        self.assertEqual(var_nz["total_matched"], 2)
        self.assertEqual(len(var_nz["items"]), 1)
        self.assertEqual(var_nz["items"][0], {"id": 1, "name": "击破数", "value": 25})

        var_by_id = self.ws.query_variables("Save01.rvdata2", query="3")
        self.assertEqual(var_by_id["items"], [{"id": 3, "name": "章节进度", "value": -12}])

    def test_mutate_save_standard_dry_run_and_apply_with_backups(self) -> None:
        save_path = self.save_dir / "Save01.rvdata2"
        orig_bytes = save_path.read_bytes()

        ops = {
            "gold": 999999,
            "move_speed": 6,
            "through": True,
            "encounter_disabled": True,
            "save_disabled": False,
            "menu_disabled": True,
            "formation_disabled": True,
            "teleport": {"map_id": 12, "x": 22, "y": 33},
            "switches": {
                2: True,   # 原 False -> True
                3: True,   # 原 NIL -> True
                6: True,   # 越界自动扩容 Array
            },
            "variables": {
                1: -50000,  # 正数改大负数
                2: 777,     # 原 NIL -> Fixnum
                5: -124,    # 越界自动扩容 + 负边界值
            },
            "actors": [
                {"actor_id": 1, "hp": 9999, "mp": 888, "level": 99, "name": "勇者路卡", "nickname": "破界者"},
            ],
            "inventory": [
                {"kind": "items", "item_id": 1, "count": 99},   # 原位改数
                {"kind": "items", "item_id": 2, "count": 0},    # 归零从标准 Hash 删除
                {"kind": "items", "item_id": 5, "count": 7},    # 标准 Hash 新增条目
                {"kind": "weapons", "item_id": 3, "count": 1},  # 新增武器
            ],
        }

        # 1. dry_run=True：校验全绿但绝不改文件也不建 _versions
        dry = self.ws.mutate_save("Save01.rvdata2", ops, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertTrue(dry["verified"])
        self.assertIsNone(dry["backup_path"])
        self.assertEqual(save_path.read_bytes(), orig_bytes)
        self.assertFalse((self.save_dir / "_versions").exists())

        # 2. 正式落盘
        res = self.ws.mutate_save("Save01.rvdata2", ops, dry_run=False)
        self.assertTrue(res["applied"])
        self.assertTrue(res["verified"])
        self.assertIsNotNone(res["backup_path"])
        bk1 = Path(res["backup_path"])
        self.assertTrue(bk1.is_file())
        self.assertEqual(bk1.read_bytes(), orig_bytes)

        # 3. 回读核验每一项修改结果（跨地图传送走预约机制，不原地篡改 Game_Map.@map_id 与旧地图坐标）
        after = self.ws.inspect_save("Save01.rvdata2")
        self.assertEqual(after["gold"], 999999)
        self.assertEqual(after["map_id"], 12)
        self.assertEqual(after["map_name"], "口袋魔王城")
        self.assertEqual(
            after["pending_transfer"],
            {"map_id": 12, "map_name": "口袋魔王城", "x": 22, "y": 33, "direction": 0, "from_map_id": 1},
        )
        self.assertEqual(after["player"], {"x": 10, "y": 15, "move_speed": 6, "through": True})
        self.assertEqual(
            after["system"],
            {
                "encounter_disabled": True,
                "save_disabled": False,
                "menu_disabled": True,
                "formation_disabled": True,
            },
        )
        actor1 = next(a for a in after["actors"] if a["actor_id"] == 1)
        self.assertEqual(actor1["hp"], 9999)
        self.assertEqual(actor1["mp"], 888)
        self.assertEqual(actor1["level"], 99)
        self.assertEqual(actor1["name"], "勇者路卡")
        self.assertEqual(actor1["nickname"], "破界者")

        self.assertEqual(
            after["inventory"]["items"],
            [
                {"id": 1, "name": "回复药草", "count": 99},
                {"id": 5, "name": "凤凰尾", "count": 7},
            ],
        )
        self.assertEqual(
            after["inventory"]["weapons"],
            [
                {"id": 1, "name": "铁剑", "count": 1},
                {"id": 3, "name": "天使之刃", "count": 1},
            ],
        )

        # 校验底层二进制：Game_Map.@map_id 保持 1 未改，Game_Player 预约字段正确落盘
        chunks = parse_all_chunks(save_path.read_bytes())
        _, root1, sr1 = chunks[1]
        sections = dict((k[1], v) for k, v in root1[1])
        map_node = sections["map"]
        player_node = sections["player"]
        self.assertEqual(unwrap_int(map_node[2]["@map_id"], sr1), 1)
        self.assertEqual(unwrap_bool(player_node[2]["@transferring"], sr1), True)
        self.assertEqual(unwrap_int(player_node[2]["@new_map_id"], sr1), 12)
        self.assertEqual(unwrap_int(player_node[2]["@new_x"], sr1), 22)
        self.assertEqual(unwrap_int(player_node[2]["@new_y"], sr1), 33)
        self.assertAlmostEqual(unwrap_float(player_node[2]["@real_x"], sr1) or 0.0, 10.0)
        self.assertAlmostEqual(unwrap_float(player_node[2]["@real_y"], sr1) or 0.0, 15.0)

        # 校验开关与变量（含越界扩容与负数）
        sw_all = {x["id"]: x["value"] for x in self.ws.query_switches("Save01.rvdata2")["items"]}
        self.assertTrue(sw_all[1] and sw_all[2] and sw_all[3] and sw_all[6])
        self.assertFalse(sw_all[4])
        var_all = {x["id"]: x["value"] for x in self.ws.query_variables("Save01.rvdata2")["items"]}
        self.assertEqual(var_all[1], -50000)
        self.assertEqual(var_all[2], 777)
        self.assertEqual(var_all[3], -12)
        self.assertEqual(var_all[5], -124)

        # 4. JSON 字符串数字键（如 MCP 传参）及同一秒内二次写盘不应覆盖上次备份
        res2 = self.ws.mutate_save(
            "Save01.rvdata2",
            {"gold": 555, "switches": {"4": True}, "variables": {"4": -42}},
        )
        bk2 = Path(res2["backup_path"])
        self.assertNotEqual(bk1, bk2)
        self.assertTrue(bk1.is_file() and bk2.is_file())
        self.assertEqual(bk1.read_bytes(), orig_bytes)
        sw_after2 = {x["id"]: x["value"] for x in self.ws.query_switches("Save01.rvdata2")["items"]}
        var_after2 = {x["id"]: x["value"] for x in self.ws.query_variables("Save01.rvdata2")["items"]}
        self.assertTrue(sw_after2[4])
        self.assertEqual(var_after2[4], -42)

    def test_mutate_save_modded_item_list_and_hash_switches_vars(self) -> None:
        res = self.ws.mutate_save(
            "Save02.rvdata2",
            {
                "switches": {2: True, 10: True},      # Hash 已有改写 + 新增
                "variables": {2: 321, 9: -257},       # Hash 已有改写 + 新增负数
                "inventory": [
                    {"kind": "items", "item_id": 1, "count": 50},  # Item_List 下标定位 Item_Data
                    {"kind": "items", "item_id": 5, "count": 12},  # Item_List 显式 @item_id 定位
                    {"kind": "armors", "item_id": 2, "count": 0},  # Item_List 归零保留对象
                ],
            },
        )
        self.assertTrue(res["applied"])
        after = self.ws.inspect_save("Save02.rvdata2")
        self.assertEqual(
            after["inventory"]["items"],
            [
                {"id": 1, "name": "回复药草", "count": 50},
                {"id": 5, "name": "凤凰尾", "count": 12},
            ],
        )
        self.assertEqual(after["inventory"]["armors"], [])

        sw_all = {x["id"]: x["value"] for x in self.ws.query_switches("Save02.rvdata2")["items"]}
        self.assertTrue(sw_all[1] and sw_all[2] and sw_all[10])
        var_all = {x["id"]: x["value"] for x in self.ws.query_variables("Save02.rvdata2")["items"]}
        self.assertEqual(var_all[2], 321)
        self.assertEqual(var_all[9], -257)

        # Item_List 中未初始化的槽位拒绝破坏对象表
        with self.assertRaises(VxAceError):
            self.ws.mutate_save(
                "Save02.rvdata2",
                {"inventory": [{"kind": "items", "item_id": 3, "count": 1}]},
            )

    def test_wash_actor_names_with_links_and_conflict_handling(self) -> None:
        # 1. [P0-4] 角色名被非目标外部字段（@cached_name_ref）经 LINK 共享：必须跳过防串改并记入 conflicts
        (self.save_dir / "Save03.rvdata2").write_bytes(
            _build_standard_save_bytes(with_shared_link_names=True)
        )
        res = self.ws.wash_actor_names("Save03.rvdata2", dry_run=False)
        self.assertTrue(res["applied"])
        self.assertEqual(res["name_updates"], 2)  # actor 1 共享跳过，actor 2 & 3 正常清洗
        self.assertEqual(res["nickname_updates"], 2)  # actor 3 在 DB 中 nickname 为空，应跳过
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["field"], "actor[1].@name")
        self.assertEqual(res["conflicts"][0]["reason"], "shared_link_external_ref")

        after = self.ws.inspect_save("Save03.rvdata2")
        by_id = {a["actor_id"]: a for a in after["actors"]}
        self.assertEqual(by_id[1]["name"], "Luka")
        self.assertEqual(by_id[1]["nickname"], "见习勇者")
        self.assertEqual(by_id[2]["name"], "爱丽丝")
        self.assertEqual(by_id[2]["nickname"], "魔王十六世")
        self.assertEqual(by_id[3]["name"], "索尼娅")
        self.assertEqual(by_id[3]["nickname"], "KeepMe")
        # 外部缓存字段未被串改
        chunks = parse_all_chunks((self.save_dir / "Save03.rvdata2").read_bytes())
        _, root1, sr1 = chunks[1]
        actors_arr = dict((k[1], v) for k, v in root1[1])["actors"][2]["@data"][1]
        self.assertEqual(unwrap_str(actors_arr[1][2]["@cached_name_ref"], sr1)[0], "Luka")

        # 2. 两角色共享同一 STR 但目标译名不同：两者均跳过不串改，清晰记录 conflicts
        (self.save_dir / "Save04.rvdata2").write_bytes(
            _build_standard_save_bytes(with_conflicting_link_names=True)
        )
        res_conf = self.ws.wash_actor_names("Save04.rvdata2", dry_run=False)
        self.assertTrue(res_conf["verified"])
        self.assertEqual(len(res_conf["conflicts"]), 1)
        self.assertEqual(res_conf["conflicts"][0]["field"], "actor[2].@name")
        after_conf = self.ws.inspect_save("Save04.rvdata2")
        conf_by_id = {a["actor_id"]: a for a in after_conf["actors"]}
        self.assertEqual(conf_by_id[1]["name"], "SharedRaw")
        self.assertEqual(conf_by_id[2]["name"], "SharedRaw")

        # 3. 全部引用点均为本次洗名目标且目标译名一致（无外部引用）：安全放行同步清洗
        shared_same = RubyShared("OldTwin")
        twin_actors = [
            None,
            RubyObject("RPG::Actor", {"@id": 1, "@name": "双子星", "@nickname": "", "@description": "", "@class_id": 1, "@initial_level": 1, "@max_level": 99}),
            RubyObject("RPG::Actor", {"@id": 2, "@name": "双子星", "@nickname": "", "@description": "", "@class_id": 2, "@initial_level": 1, "@max_level": 99}),
        ]
        twin_game = Path(self._tmp.name) / "TwinLinkGame"
        _build_synthetic_database(twin_game / "Data")
        (twin_game / "Data" / "Actors.rvdata2").write_bytes(dump_marshal(twin_actors))
        (twin_game / "Save").mkdir(parents=True)
        twin_save = dump_marshal_chunks(
            [
                {RubySymbol("playtime_s"): "00:05:00"},
                {
                    RubySymbol("actors"): RubyObject(
                        "Game_Actors",
                        {
                            "@data": [
                                None,
                                RubyObject("Game_Actor", {"@actor_id": 1, "@name": shared_same, "@nickname": "", "@class_id": 1, "@level": 1, "@hp": 100, "@mp": 10}),
                                RubyObject("Game_Actor", {"@actor_id": 2, "@name": shared_same, "@nickname": "", "@class_id": 2, "@level": 1, "@hp": 100, "@mp": 10}),
                            ]
                        },
                    ),
                    RubySymbol("party"): RubyObject("Game_Party", {"@gold": 0, "@steps": 0, "@actors": [1, 2], "@items": {}, "@weapons": {}, "@armors": {}}),
                    RubySymbol("system"): RubyObject("Game_System", {"@save_disabled": False, "@menu_disabled": False, "@encounter_disabled": False, "@formation_disabled": False}),
                    RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None]}),
                    RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None]}),
                    RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 1}),
                    RubySymbol("player"): RubyObject("Game_Player", {"@x": 0, "@y": 0, "@move_speed": 4, "@through": False}),
                },
            ]
        )
        (twin_game / "Save" / "Save01.rvdata2").write_bytes(twin_save)
        ws_twin = VxAceWorkspace(twin_game)
        res_twin = ws_twin.wash_actor_names("Save01.rvdata2", dry_run=False)
        self.assertTrue(res_twin["applied"])
        self.assertEqual(res_twin["conflicts"], [])
        self.assertEqual(res_twin["name_updates"], 2)
        self.assertEqual([a["name"] for a in ws_twin.inspect_save("Save01.rvdata2")["actors"]], ["双子星", "双子星"])

    def test_diff_saves(self) -> None:
        (self.save_dir / "Save05.rvdata2").write_bytes(_build_standard_save_bytes())
        self.ws.mutate_save(
            "Save05.rvdata2",
            {
                "gold": 2500,
                "through": True,
                "teleport": {"map_id": 12, "x": 4, "y": 8},
                "switches": {2: True},
                "variables": {1: 100, 3: -20},
                "inventory": [{"kind": "items", "item_id": 1, "count": 10}],
            },
        )
        diff = self.ws.diff_saves("Save01.rvdata2", "Save05.rvdata2")
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["gold"]["delta"], 1300)
        self.assertTrue(diff["map"]["changed"])
        self.assertEqual(diff["map"]["after"]["map_id"], 12)
        self.assertEqual(diff["player"]["through"], {"before": False, "after": True})
        self.assertEqual(diff["switches"][0]["id"], 2)
        self.assertEqual({v["id"]: v["delta"] for v in diff["variables"]}, {1: 75, 3: -8})
        self.assertEqual(diff["inventory"]["items"][0]["delta"], 5)

        # 相同存档无差异
        same = self.ws.diff_saves("Save01.rvdata2", "Save01.rvdata2")
        self.assertFalse(same["has_changes"])

    def test_system_sounds_inspect_mute_restore_and_shared_link_guard(self) -> None:
        sys_path = self.data_dir / "System.rvdata2"
        orig_sys = sys_path.read_bytes()

        sounds = self.ws.inspect_system_sounds()
        self.assertEqual(sounds[0]["name"], "Cursor2")
        self.assertEqual(sounds[1]["name"], "Decision1")
        self.assertFalse(sounds[0]["muted"])

        # dry_run 不改盘
        dry = self.ws.mutate_system_sounds([{"index": 0, "mute": True}, {"index": 1, "name": ""}], dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertFalse(dry["applied"])
        self.assertEqual(sys_path.read_bytes(), orig_sys)
        self.assertFalse((self.data_dir / "_versions").exists())

        # 正式静音 + 改音量
        muted = self.ws.mutate_system_sounds(
            [
                {"index": 0, "name": ""},
                {"index": 1, "mute": True},
                {"index": 2, "volume": 40, "pitch": 110},
            ]
        )
        self.assertTrue(muted["applied"])
        self.assertTrue(Path(muted["backup_path"]).is_file())
        self.assertEqual(Path(muted["backup_path"]).read_bytes(), orig_sys)

        sounds_after = self.ws.inspect_system_sounds()
        self.assertEqual(sounds_after[0]["name"], "")
        self.assertTrue(sounds_after[0]["muted"])
        self.assertEqual(sounds_after[1]["name"], "")
        self.assertEqual(sounds_after[2]["volume"], 40)
        self.assertEqual(sounds_after[2]["pitch"], 110)

        # 恢复指定音效名
        restored = self.ws.mutate_system_sounds([{"index": 0, "name": "Cursor2"}])
        self.assertTrue(restored["applied"])
        self.assertEqual(self.ws.inspect_system_sounds()[0]["name"], "Cursor2")

        # 共享 LINK 保护测试：若两个槽位共享同一个 STR，仅改其中一个必须拒绝！
        shared_se = RubyShared("SharedBeep")
        shared_sys = RubyObject(
            "RPG::System",
            {
                "@game_title": "共享测试",
                "@switches": [None],
                "@variables": [None],
                "@sounds": [
                    RubyObject("RPG::SE", {"@name": shared_se, "@volume": 80, "@pitch": 100}),
                    RubyObject("RPG::SE", {"@name": shared_se, "@volume": 80, "@pitch": 100}),
                ],
            },
        )
        sys_path.write_bytes(dump_marshal(shared_sys))
        with self.assertRaises(VxAceError):
            self.ws.mutate_system_sounds([{"index": 0, "name": ""}])
        # 若所有共享槽位一并更新为相同目标名，则安全放行
        both_ok = self.ws.mutate_system_sounds([{"index": 0, "name": ""}, {"index": 1, "name": ""}])
        self.assertTrue(both_ok["applied"])
        self.assertEqual([s["name"] for s in self.ws.inspect_system_sounds()], ["", ""])

    def test_security_path_traversal_and_invalid_args_rejected(self) -> None:
        bad_names = [
            "",
            "   ",
            "Save01.rvdata2 ",
            "../Data/System.rvdata2",
            "..\\Data\\System.rvdata2",
            "sub/Save01.rvdata2",
            "_versions/Save01.rvdata2",
            "C:\\Save01.rvdata2",
            "/etc/passwd.rvdata2",
            "Save01.json",
            ".rvdata2",
            "..rvdata2",
            "Save01\x00.rvdata2",
        ]
        for bad in bad_names:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                self.ws.inspect_save(bad)
            with self.assertRaises(ValueError, msg=f"Should reject mutate on {bad!r}"):
                self.ws.mutate_save(bad, {"gold": 1})

        # 非法参数校验
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"move_speed": 7})
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"move_speed": 0})
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"unknown_field": 1})
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"gold": -10})

    def test_single_chunk_save_and_corrupt_save_resilience(self) -> None:
        # 单 chunk 存档（无 header）与损坏存档共存时 summary 不崩溃
        single = dump_marshal(
            {
                RubySymbol("party"): RubyObject(
                    "Game_Party",
                    {"@gold": 333, "@steps": 12, "@actors": [], "@items": {}, "@weapons": {}, "@armors": {}},
                ),
                RubySymbol("system"): RubyObject(
                    "Game_System",
                    {
                        "@save_disabled": False,
                        "@menu_disabled": False,
                        "@encounter_disabled": False,
                        "@formation_disabled": False,
                    },
                ),
                RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None]}),
                RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None]}),
                RubySymbol("actors"): RubyObject("Game_Actors", {"@data": [None]}),
                RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 1}),
                RubySymbol("player"): RubyObject(
                    "Game_Player", {"@x": 1, "@y": 2, "@move_speed": 4, "@through": False}
                ),
            }
        )
        (self.save_dir / "Save98.rvdata2").write_bytes(single)
        (self.save_dir / "Save99.rvdata2").write_bytes(b"NOT_MARSHAL_DATA")

        summary = self.ws.summary()
        by_name = {s["name"]: s for s in summary["saves"]}
        self.assertEqual(by_name["Save98.rvdata2"]["chunks"], 1)
        self.assertIn("error", by_name["Save99.rvdata2"])

        # 空 Hash 背包新增条目也能零漂移成功
        res = self.ws.mutate_save(
            "Save98.rvdata2",
            {"inventory": [{"kind": "items", "item_id": 1, "count": 3}]},
        )
        self.assertTrue(res["applied"])
        insp = self.ws.inspect_save("Save98.rvdata2")
        self.assertEqual(insp["inventory"]["items"], [{"id": 1, "name": "回复药草", "count": 3}])

        # 缺失目录 summary 返回 valid=False
        missing_ws = VxAceWorkspace(Path(self._tmp.name) / "NonExistentGame")
        missing_sum = missing_ws.summary()
        self.assertFalse(missing_sum["valid"])
        self.assertFalse(missing_sum["has_dataex_cache"])
        self.assertIsNone(missing_sum["dataex_size_bytes"])

    def test_dataex_cache_detection_sync_and_large_skip(self) -> None:
        # 1. 无 DataEx.rvdata2 时 summary 与 mutate_system_sounds 清晰报告未检测到
        sum_no = self.ws.summary()
        self.assertFalse(sum_no["has_dataex_cache"])
        self.assertIsNone(sum_no["dataex_size_bytes"])
        no_dx = self.ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=True)
        self.assertEqual(no_dx["dataex_sync"], {"detected": False, "action": "not_found"})

        # 2. 构造带 :system (Symbol) 键的小体积 DataEx.rvdata2 缓存
        def _make_dataex_system() -> RubyObject:
            return RubyObject(
                "RPG::System",
                {
                    "@game_title": "洁净室幻想录",
                    "@switches": [None, "序章开始"],
                    "@variables": [None, "击破数"],
                    "@sounds": [
                        RubyObject("RPG::SE", {"@name": "Cursor2", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Decision1", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Cancel2", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Buzzer1", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Equip1", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Save", "@volume": 80, "@pitch": 100}),
                        RubyObject("RPG::SE", {"@name": "Load", "@volume": 80, "@pitch": 100}),
                    ],
                },
            )

        dataex_path = self.data_dir / "DataEx.rvdata2"
        dataex_orig = dump_marshal({RubySymbol("system"): _make_dataex_system(), RubySymbol("actors"): [None]})
        dataex_path.write_bytes(dataex_orig)

        sum_yes = self.ws.summary()
        self.assertTrue(sum_yes["has_dataex_cache"])
        self.assertEqual(sum_yes["dataex_size_bytes"], len(dataex_orig))

        # 2a. dry_run=True 时规划并验证补丁，但不改盘、不建备份
        dry_dx = self.ws.mutate_system_sounds([{"index": 0, "mute": True}, {"index": 2, "volume": 35}], dry_run=True)
        self.assertTrue(dry_dx["dataex_sync"]["detected"])
        self.assertEqual(dry_dx["dataex_sync"]["action"], "patched")
        self.assertFalse(dry_dx["dataex_sync"]["applied"])
        self.assertTrue(dry_dx["dataex_sync"]["verified"])
        self.assertIsNone(dry_dx["dataex_sync"]["backup_path"])
        self.assertEqual(dataex_path.read_bytes(), dataex_orig)

        # 2b. dry_run=False 时同步补丁、备份 DataEx.rvdata2 到 Data/_versions/ 并回读核验
        real_dx = self.ws.mutate_system_sounds(
            [{"index": 0, "mute": True}, {"index": 2, "volume": 35}],
            dry_run=False,
        )
        self.assertTrue(real_dx["applied"])
        self.assertEqual(real_dx["dataex_sync"]["action"], "patched")
        self.assertTrue(real_dx["dataex_sync"]["applied"])
        dx_bk = Path(real_dx["dataex_sync"]["backup_path"])
        self.assertTrue(dx_bk.is_file())
        self.assertEqual(dx_bk.read_bytes(), dataex_orig)

        # 回读 DataEx.rvdata2 验证 :system.@sounds 已同步改写
        dx_chunks = parse_all_chunks(dataex_path.read_bytes())
        _, dx_root, dx_sr = dx_chunks[0]
        dx_sys = dict((k[1], v) for k, v in dx_root[1])["system"]
        dx_sounds = dx_sys[2]["@sounds"][1]
        self.assertEqual(unwrap_str(dx_sounds[0][2]["@name"], dx_sr)[0], "")
        self.assertEqual(unwrap_int(dx_sounds[2][2]["@volume"], dx_sr), 35)
        self.assertEqual(unwrap_str(dx_sounds[1][2]["@name"], dx_sr)[0], "Decision1")

        # 2c. 再次执行同样静音操作 -> unchanged
        noop_dx = self.ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=False)
        self.assertEqual(noop_dx["dataex_sync"]["action"], "unchanged")
        self.assertFalse(noop_dx["dataex_sync"]["applied"])

        # 2d. 兼容字符串键 "system"
        dataex_str_key = dump_marshal({"system": _make_dataex_system()})
        dataex_path.write_bytes(dataex_str_key)
        str_res = self.ws.mutate_system_sounds([{"index": 1, "mute": True}], dry_run=False)
        self.assertEqual(str_res["dataex_sync"]["action"], "patched")
        self.assertTrue(str_res["dataex_sync"]["applied"])
        dx_str_chunks = parse_all_chunks(dataex_path.read_bytes())
        _, dx_str_root, dx_str_sr = dx_str_chunks[0]
        dx_str_sys = dx_str_root[1][0][1]
        self.assertEqual(unwrap_str(dx_str_sys[2]["@sounds"][1][1][2]["@name"], dx_str_sr)[0], "")

        # 3. sync_dataex=False 显式禁用同步
        dis_res = self.ws.mutate_system_sounds([{"index": 3, "mute": True}], dry_run=True, sync_dataex=False)
        self.assertEqual(dis_res["dataex_sync"]["action"], "disabled")

        # 4. 超大 DataEx.rvdata2（> 16 MiB）默认跳过保护，不解析长耗时大文件；传 sync_dataex_large=True 才同步
        large_payload = dump_marshal(
            {
                RubySymbol("system"): _make_dataex_system(),
                RubySymbol("blob"): RubyRawStr(b"X" * (16 * 1024 * 1024 + 1024)),
            }
        )
        dataex_path.write_bytes(large_payload)
        self.assertGreater(self.ws.summary()["dataex_size_bytes"], 16 * 1024 * 1024)

        skipped = self.ws.mutate_system_sounds([{"index": 3, "mute": True}], dry_run=False)
        self.assertTrue(skipped["applied"])
        self.assertEqual(skipped["dataex_sync"]["action"], "skipped_large_cache")
        self.assertEqual(skipped["dataex_sync"]["size_bytes"], len(large_payload))
        self.assertIn("--sync-dataex", skipped["dataex_sync"]["hint"])
        # 超大文件字节一字未改
        self.assertEqual(dataex_path.read_bytes(), large_payload)

        # 显式 sync_dataex_large=True 时成功原位补丁回读验证
        forced = self.ws.mutate_system_sounds(
            [{"index": 3, "mute": True}],
            dry_run=False,
            sync_dataex_large=True,
        )
        self.assertEqual(forced["dataex_sync"]["action"], "patched")
        self.assertTrue(forced["dataex_sync"]["applied"])
        self.assertTrue(forced["dataex_sync"]["verified"])

    def test_wrapped_party_actors_object(self) -> None:
        """魔改工程将 Game_Party.@actors 包装为 OBJ(@data=ARRAY) 时仍能正确识别在队角色。"""
        party = RubyObject(
            "Game_Party",
            {
                "@gold": 777,
                "@steps": 12,
                "@actors": RubyObject("Game_Party::BattleMember", {"@data": [1, 2]}),
                "@items": {},
                "@weapons": {},
                "@armors": {},
            },
        )
        actors = RubyObject(
            "Game_Actors",
            {
                "@data": [
                    None,
                    RubyObject("Game_Actor", {"@actor_id": 1, "@name": "Luka", "@nickname": "", "@class_id": 1, "@level": 10, "@hp": 100, "@mp": 50}),
                    RubyObject("Game_Actor", {"@actor_id": 2, "@name": "Alice", "@nickname": "", "@class_id": 2, "@level": 12, "@hp": 120, "@mp": 80}),
                    RubyObject("Game_Actor", {"@actor_id": 3, "@name": "Bench", "@nickname": "", "@class_id": 1, "@level": 5, "@hp": 60, "@mp": 20}),
                ]
            },
        )
        save_bytes = dump_marshal_chunks(
            [
                {RubySymbol("playtime_s"): "00:10:00"},
                {
                    RubySymbol("party"): party,
                    RubySymbol("actors"): actors,
                    RubySymbol("player"): RubyObject("Game_Player", {"@x": 1, "@y": 2, "@move_speed": 4, "@through": False}),
                    RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 1}),
                    RubySymbol("system"): RubyObject("Game_System", {"@save_disabled": False, "@menu_disabled": False, "@encounter_disabled": False, "@formation_disabled": False}),
                    RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None, False]}),
                    RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None, 0]}),
                },
            ]
        )
        (self.ws.save_dir / "Save99.rvdata2").write_bytes(save_bytes)
        info = self.ws.inspect_save("Save99.rvdata2")
        self.assertEqual(info["party_actor_ids"], [1, 2])
        in_party = {a["actor_id"]: a["in_party"] for a in info["actors"]}
        self.assertEqual(in_party, {1: True, 2: True, 3: False})

    def test_bignum_and_non_scalar_variables_are_json_safe(self) -> None:
        """Ruby BIGNUM、非有限浮点与复杂对象变量解包后均应 100% 可 JSON 序列化。"""
        import json

        from jizai_rpg.marshal48 import unwrap_int, unwrap_scalar

        big_val = 60_685_660_000_000_000
        big_bytes = big_val.to_bytes(8, "little")
        raw_pos = b"\x04\x08l+" + encode_marshal_long(len(big_bytes) // 2) + big_bytes
        raw_neg = b"\x04\x08l-" + encode_marshal_long(len(big_bytes) // 2) + big_bytes
        _, node_pos, sr_pos = parse_all_chunks(raw_pos)[0]
        _, node_neg, sr_neg = parse_all_chunks(raw_neg)[0]
        self.assertEqual(unwrap_int(node_pos, sr_pos), big_val)
        self.assertEqual(unwrap_scalar(node_pos, sr_pos), big_val)
        self.assertEqual(unwrap_int(node_neg, sr_neg), -big_val)
        self.assertEqual(unwrap_scalar(node_neg, sr_neg), -big_val)

        # 非有限浮点与复杂 OBJ / bytes 节点绝不泄漏原始 bytes 或 NaN
        self.assertEqual(unwrap_scalar(float("nan")), "nan")
        self.assertEqual(unwrap_scalar(float("inf")), "inf")
        self.assertEqual(unwrap_scalar(("OBJ", "Game_Custom", {}, 0, 10)), "<OBJ:Game_Custom>")
        self.assertEqual(unwrap_scalar(b"\x01\x02\x03"), "<BYTES:3>")
        encoded = json.dumps(
            {
                "pos": unwrap_scalar(node_pos, sr_pos),
                "neg": unwrap_scalar(node_neg, sr_neg),
                "nan": unwrap_scalar(float("nan")),
                "obj": unwrap_scalar(("OBJ", "Game_Custom", {}, 0, 10)),
            },
            allow_nan=False,
        )
        self.assertIn(str(big_val), encoded)

    def test_hash_actor_level_inspect_and_mutate(self) -> None:
        """魔改工程将 Game_Actor.@level 存为 {:base, :class, :tribe} Hash 时支持读取与原位修改 :base。"""
        actor1 = RubyObject(
            "Game_Actor",
            {
                "@actor_id": 1,
                "@name": "Luka",
                "@nickname": "",
                "@class_id": 1,
                "@level": {
                    RubySymbol("base"): 60,
                    RubySymbol("class"): 10,
                    RubySymbol("tribe"): 8,
                },
                "@hp": 5000,
                "@mp": 300,
            },
        )
        save_bytes = dump_marshal_chunks(
            [
                {RubySymbol("playtime_s"): "10:00:00"},
                {
                    RubySymbol("party"): RubyObject(
                        "Game_Party",
                        {"@gold": 100, "@steps": 5, "@actors": [1], "@items": {}, "@weapons": {}, "@armors": {}},
                    ),
                    RubySymbol("actors"): RubyObject("Game_Actors", {"@data": [None, actor1]}),
                    RubySymbol("player"): RubyObject("Game_Player", {"@x": 1, "@y": 1, "@move_speed": 4, "@through": False}),
                    RubySymbol("map"): RubyObject("Game_Map", {"@map_id": 1}),
                    RubySymbol("system"): RubyObject("Game_System", {"@save_disabled": False, "@menu_disabled": False, "@encounter_disabled": False, "@formation_disabled": False}),
                    RubySymbol("switches"): RubyObject("Game_Switches", {"@data": [None, False]}),
                    RubySymbol("variables"): RubyObject("Game_Variables", {"@data": [None, 0]}),
                },
            ]
        )
        (self.ws.save_dir / "Save98.rvdata2").write_bytes(save_bytes)
        before = self.ws.inspect_save("Save98.rvdata2")
        self.assertEqual(before["actors"][0]["level"], 60)
        self.assertEqual(before["actors"][0]["level_detail"], {"base": 60, "class": 10, "tribe": 8})

        res = self.ws.mutate_save("Save98.rvdata2", {"actors": [{"actor_id": 1, "level": 99}]}, dry_run=False)
        self.assertTrue(res["applied"])
        self.assertTrue(res["verified"])
        after = self.ws.inspect_save("Save98.rvdata2")
        self.assertEqual(after["actors"][0]["level"], 99)
        self.assertEqual(after["actors"][0]["level_detail"], {"base": 99, "class": 10, "tribe": 8})

    def test_list_backups_and_restore_backup_end_to_end(self) -> None:
        """覆盖 list_backups / restore_backup 的排序、dry_run、二次留底及 Data/Save 双域回滚。"""
        # 初始无 _versions 目录时返回空列表
        self.assertEqual(self.ws.list_backups(), [])
        self.assertEqual(self.ws.list_backups(limit=0), [])
        with self.assertRaises(ValueError):
            self.ws.list_backups(limit=-1)
        with self.assertRaises(ValueError):
            self.ws.list_backups(limit=True)  # type: ignore[arg-type]

        # 执行两次存档改写与一次系统音效改写，产生 Save/_versions 与 Data/_versions 备份
        r1 = self.ws.mutate_save("Save01.rvdata2", {"gold": 50000}, dry_run=False)
        r2 = self.ws.mutate_save("Save01.rvdata2", {"gold": 99999}, dry_run=False)
        rs = self.ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=False)
        self.assertTrue(r1["applied"] and r2["applied"] and rs["applied"])
        self.assertEqual(self.ws.inspect_save("Save01.rvdata2")["gold"], 99999)
        self.assertTrue(self.ws.inspect_system_sounds()[0]["muted"])

        # 在备份目录放入非法杂项文件与隐藏子目录，验证 list_backups 静默跳过
        junk_dir = self.save_dir / "_versions" / "20260101_000000_junk"
        junk_dir.mkdir(parents=True, exist_ok=True)
        (junk_dir / "notes.txt").write_text("ignore me", encoding="utf-8")
        hidden_dir = self.save_dir / "_versions" / ".hidden_tag"
        hidden_dir.mkdir(parents=True, exist_ok=True)
        (hidden_dir / "Save01.rvdata2").write_bytes(_build_standard_save_bytes())

        backups = self.ws.list_backups()
        self.assertEqual(len(backups), 3)
        self.assertEqual(len(self.ws.list_backups(limit=2)), 2)

        for item in backups:
            self.assertIn(item["scope"], ("save", "data"))
            self.assertNotIn("\\", item["backup_rel_path"])
            self.assertRegex(item["mtime"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
            self.assertGreater(item["size"], 0)
            self.assertTrue(item["target_name"].endswith(".rvdata2"))

        rel_r1 = Path(r1["backup_path"]).resolve().relative_to(self.ws.game_dir).as_posix()
        rel_rs = Path(rs["backup_path"]).resolve().relative_to(self.ws.game_dir).as_posix()
        listed_paths = {b["backup_rel_path"] for b in backups}
        self.assertIn(rel_r1, listed_paths)
        self.assertIn(rel_rs, listed_paths)

        # 1. dry_run=True 不改盘也不生成 pre_restore 留底
        dry = self.ws.restore_backup(rel_r1, dry_run=True)
        self.assertFalse(dry["restored"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["scope"], "save")
        self.assertEqual(dry["target_name"], "Save01.rvdata2")
        self.assertEqual(dry["backup_rel_path"], rel_r1)
        self.assertIsNone(dry["pre_restore_backup"])
        self.assertIsNone(dry["pre_restore_rel_path"])
        self.assertEqual(self.ws.inspect_save("Save01.rvdata2")["gold"], 99999)

        # 2. 正式恢复 Save01.rvdata2 到初始 gold=1200，同时自动生成 pre_restore 留底（保留 gold=99999）
        restored_save = self.ws.restore_backup(rel_r1, dry_run=False)
        self.assertTrue(restored_save["restored"])
        self.assertFalse(restored_save["dry_run"])
        self.assertEqual(restored_save["scope"], "save")
        self.assertEqual(restored_save["target_name"], "Save01.rvdata2")
        self.assertIsNotNone(restored_save["pre_restore_backup"])
        self.assertIsNotNone(restored_save["pre_restore_rel_path"])
        self.assertIn("_pre_restore/", restored_save["pre_restore_rel_path"])
        self.assertTrue(Path(restored_save["pre_restore_backup"]).is_file())
        self.assertEqual(self.ws.inspect_save("Save01.rvdata2")["gold"], 1200)

        # 反向恢复 pre_restore 留底应可将 gold 再次恢复回 99999
        re_restored = self.ws.restore_backup(restored_save["pre_restore_rel_path"], dry_run=False)
        self.assertTrue(re_restored["restored"])
        self.assertEqual(self.ws.inspect_save("Save01.rvdata2")["gold"], 99999)

        # 3. 正式恢复 Data/System.rvdata2 备份，解除静音并产生 Data/_versions/..._pre_restore 留底
        restored_data = self.ws.restore_backup(rel_rs, dry_run=False)
        self.assertTrue(restored_data["restored"])
        self.assertEqual(restored_data["scope"], "data")
        self.assertEqual(restored_data["target_name"], "System.rvdata2")
        self.assertTrue(restored_data["pre_restore_rel_path"].startswith("Data/_versions/"))
        self.assertEqual(self.ws.inspect_system_sounds()[0]["name"], "Cursor2")
        self.assertFalse(self.ws.inspect_system_sounds()[0]["muted"])

    def test_backup_security_traversal_corrupt_and_symlink_blocked(self) -> None:
        """拦截路径穿越、畸形路径、损坏 Marshal 备份与符号链接注入。"""
        orig_save = (self.save_dir / "Save01.rvdata2").read_bytes()

        # 非法路径与穿越向量全部抛 ValueError
        bad_paths = [
            "",
            "   ",
            "Save/_versions/tag/Save01.rvdata2 ",
            "../Save/_versions/tag/Save01.rvdata2",
            "Save/_versions/../Save01.rvdata2",
            "Save/_versions/tag/../Save01.rvdata2",
            "Save/Save01.rvdata2",
            "Other/_versions/tag/Save01.rvdata2",
            "Save/not_versions/tag/Save01.rvdata2",
            "Save/_versions/.hidden/Save01.rvdata2",
            "Save/_versions/tag/Save01.json",
            "Save/_versions/tag/Save01\x00.rvdata2",
            "/Save/_versions/tag/Save01.rvdata2",
            "C:/Save/_versions/tag/Save01.rvdata2",
            "Save/_versions/a/b/Save01.rvdata2",
        ]
        for bad in bad_paths:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                self.ws.restore_backup(bad)

        with self.assertRaises(ValueError):
            self.ws.restore_backup("Save/_versions/tag/Save01.rvdata2", dry_run="false")  # type: ignore[arg-type]

        # 合法 4 段格式但备份文件不存在 -> FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            self.ws.restore_backup("Save/_versions/20990101_000000_missing/Save01.rvdata2")

        # 损坏的 Marshal 备份必须被 parse_all_chunks 拦截，不得改盘也不得留底
        corrupt_dir = self.save_dir / "_versions" / "20260101_000000_corrupt"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "Save01.rvdata2").write_bytes(b"CORRUPT_NOT_MARSHAL")
        with self.assertRaises(MarshalError):
            self.ws.restore_backup("Save/_versions/20260101_000000_corrupt/Save01.rvdata2")
        self.assertEqual((self.save_dir / "Save01.rvdata2").read_bytes(), orig_save)

        # 符号链接备份必须被 list_backups 跳过且被 restore_backup 拒绝
        valid_dir = self.save_dir / "_versions" / "20260101_000001_valid"
        valid_dir.mkdir(parents=True, exist_ok=True)
        valid_bak = valid_dir / "Save01.rvdata2"
        valid_bak.write_bytes(orig_save)
        orig_is_symlink = Path.is_symlink

        def _fake_is_symlink(p: Path) -> bool:
            if p.name == "Save01.rvdata2" and "_versions" in p.parts:
                return True
            return orig_is_symlink(p)

        with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_is_symlink):
            listed = self.ws.list_backups()
            self.assertEqual([b for b in listed if "20260101_000001_valid" in b["backup_rel_path"]], [])
            with self.assertRaises(ValueError):
                self.ws.restore_backup("Save/_versions/20260101_000001_valid/Save01.rvdata2")

    def test_root_save_layout_detection_precedence(self) -> None:
        """校验根目录存档与 Save/ 子目录的三级判定优先级及空目录兼容。"""
        base = Path(self._tmp.name)

        # 1. 仅 Data/ + 根目录 Save01.rvdata2（无 Save/ 子目录），忽略目录型 .rvdata2 与非存档文件
        root_game = base / "RootOnlyGame"
        _build_synthetic_database(root_game / "Data")
        (root_game / "Save01.rvdata2").write_bytes(_build_standard_save_bytes())
        (root_game / "FakeDir.rvdata2").mkdir()
        (root_game / "Game.ini").write_text("[Game]\nTitle=Root\n", encoding="utf-8")

        ws_root = VxAceWorkspace(root_game)
        self.assertEqual(ws_root.save_dir, ws_root.game_dir)
        s_root = ws_root.summary()
        self.assertTrue(s_root["valid"])
        self.assertTrue(s_root["save_in_root"])
        self.assertEqual(s_root["save_dir"], str(ws_root.game_dir))
        self.assertEqual(s_root["save_count"], 1)
        self.assertEqual([x["name"] for x in s_root["saves"]], ["Save01.rvdata2"])

        # 2. 存在空 Save/ 目录时，因其中无 .rvdata2，仍自动识别根目录存档
        (root_game / "Save").mkdir()
        ws_empty_save_sub = VxAceWorkspace(root_game)
        self.assertEqual(ws_empty_save_sub.save_dir, ws_empty_save_sub.game_dir)
        self.assertTrue(ws_empty_save_sub.summary()["save_in_root"])

        # 3. 当 Save/ 目录内出现任意 .rvdata2 时，规则 1 优先使用 Save/ 子目录
        (root_game / "Save" / "Save02.rvdata2").write_bytes(_build_modded_item_list_save_bytes())
        ws_sub_wins = VxAceWorkspace(root_game)
        self.assertEqual(ws_sub_wins.save_dir, ws_sub_wins.game_dir / "Save")
        s_sub = ws_sub_wins.summary()
        self.assertFalse(s_sub["save_in_root"])
        self.assertEqual([x["name"] for x in s_sub["saves"]], ["Save02.rvdata2"])

        # 4. 既无 Save/ 中存档也无根目录 .rvdata2（仅 Data/ 有 .rvdata2）时，保持默认 game_dir / "Save"
        no_save_game = base / "DataOnlyGame"
        _build_synthetic_database(no_save_game / "Data")
        ws_no_save = VxAceWorkspace(no_save_game)
        self.assertEqual(ws_no_save.save_dir, ws_no_save.game_dir / "Save")
        s_no_save = ws_no_save.summary()
        self.assertFalse(s_no_save["save_in_root"])
        self.assertFalse(s_no_save["save_exists"])
        self.assertFalse(s_no_save["valid"])

        # 5. 有空 Save/ 子目录且根目录也无 .rvdata2 时，保持默认 game_dir / "Save"（与现有行为一致）
        (no_save_game / "Save").mkdir()
        ws_empty_dir = VxAceWorkspace(no_save_game)
        self.assertEqual(ws_empty_dir.save_dir, ws_empty_dir.game_dir / "Save")
        s_empty = ws_empty_dir.summary()
        self.assertFalse(s_empty["save_in_root"])
        self.assertTrue(s_empty["save_exists"])
        self.assertTrue(s_empty["valid"])
        self.assertEqual(s_empty["save_count"], 0)

    def test_root_save_layout_end_to_end_and_backup_restore(self) -> None:
        """原版 VX Ace 根目录 Save*.rvdata2 布局下端到端打通读写、洗名、对比及 3 段备份回滚。"""
        root_game = Path(self._tmp.name) / "VanillaVxAce"
        _build_synthetic_database(root_game / "Data")
        save1_orig = _build_standard_save_bytes(gold=1200, map_id=1, x=10, y=15)
        save2_orig = _build_standard_save_bytes(gold=2600, map_id=12, x=4, y=8)
        (root_game / "Save01.rvdata2").write_bytes(save1_orig)
        (root_game / "Save02.rvdata2").write_bytes(save2_orig)
        (root_game / "Game.ini").write_text("[Game]\nTitle=Vanilla\n", encoding="utf-8")

        ws = VxAceWorkspace(root_game)
        self.assertEqual(ws.save_dir, ws.game_dir)

        # 1. summary / inspect_save / diff_saves
        info = ws.summary()
        self.assertTrue(info["valid"])
        self.assertTrue(info["save_in_root"])
        self.assertEqual(info["save_count"], 2)
        self.assertEqual([s["name"] for s in info["saves"]], ["Save01.rvdata2", "Save02.rvdata2"])

        insp1 = ws.inspect_save("Save01.rvdata2")
        self.assertEqual(insp1["gold"], 1200)
        self.assertEqual(insp1["actors"][0]["name"], "Luka")
        diff = ws.diff_saves("Save01.rvdata2", "Save02.rvdata2")
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["gold"]["delta"], 1400)
        self.assertTrue(diff["map"]["changed"])

        # 2. mutate_save：先 dry_run 不改盘不建 _versions，再正式写盘
        dry_mut = ws.mutate_save("Save01.rvdata2", {"gold": 77777, "switches": {2: True}}, dry_run=True)
        self.assertTrue(dry_mut["dry_run"] and dry_mut["verified"] and not dry_mut["applied"])
        self.assertEqual((root_game / "Save01.rvdata2").read_bytes(), save1_orig)
        self.assertFalse((root_game / "_versions").exists())

        res_mut = ws.mutate_save("Save01.rvdata2", {"gold": 77777, "switches": {2: True}}, dry_run=False)
        self.assertTrue(res_mut["applied"] and res_mut["verified"])
        mut_bak = Path(res_mut["backup_path"]).resolve()
        self.assertEqual(mut_bak.parent.parent, ws.game_dir / "_versions")
        self.assertEqual(mut_bak.read_bytes(), save1_orig)
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["gold"], 77777)

        # 3. wash_actor_names：备份同样写入 <game_dir>/_versions/
        res_wash = ws.wash_actor_names("Save01.rvdata2", dry_run=False)
        self.assertTrue(res_wash["applied"] and res_wash["verified"])
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["actors"][0]["name"], "路卡")
        wash_bak = Path(res_wash["backup_path"]).resolve()
        self.assertEqual(wash_bak.parent.parent, ws.game_dir / "_versions")

        # 4. mutate_system_sounds：Data/_versions/ 保持 4 段共存
        res_snd = ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=False)
        self.assertTrue(res_snd["applied"])
        self.assertTrue(ws.inspect_system_sounds()[0]["muted"])

        # 放入非法杂项与隐藏目录，确认 list_backups 静默跳过
        junk_dir = root_game / "_versions" / "20260101_000000_junk"
        junk_dir.mkdir(parents=True, exist_ok=True)
        (junk_dir / "readme.txt").write_text("skip", encoding="utf-8")
        hidden_dir = root_game / "_versions" / ".hidden"
        hidden_dir.mkdir(parents=True, exist_ok=True)
        (hidden_dir / "Save01.rvdata2").write_bytes(save1_orig)

        # 5. list_backups：save 返回 3 段 _versions/<subdir>/<file>，data 返回 4 段 Data/_versions/...
        backups = ws.list_backups()
        self.assertEqual(len(backups), 3)
        rel_mut = mut_bak.relative_to(ws.game_dir).as_posix()
        rel_wash = wash_bak.relative_to(ws.game_dir).as_posix()
        rel_snd = Path(res_snd["backup_path"]).resolve().relative_to(ws.game_dir).as_posix()
        self.assertEqual(len(rel_mut.split("/")), 3)
        self.assertTrue(rel_mut.startswith("_versions/"))
        self.assertEqual(len(rel_wash.split("/")), 3)
        self.assertTrue(rel_snd.startswith("Data/_versions/"))

        by_path = {b["backup_rel_path"]: b for b in backups}
        self.assertIn(rel_mut, by_path)
        self.assertIn(rel_wash, by_path)
        self.assertIn(rel_snd, by_path)
        self.assertEqual(by_path[rel_mut]["scope"], "save")
        self.assertEqual(by_path[rel_wash]["scope"], "save")
        self.assertEqual(by_path[rel_snd]["scope"], "data")

        # 6. restore_backup：dry_run（含反斜杠路径归一化）-> 正式恢复 -> 反向恢复 pre_restore -> 恢复 Data
        dry_res = ws.restore_backup(rel_mut.replace("/", "\\"), dry_run=True)
        self.assertFalse(dry_res["restored"])
        self.assertTrue(dry_res["dry_run"])
        self.assertEqual(dry_res["scope"], "save")
        self.assertEqual(dry_res["backup_rel_path"], rel_mut)
        self.assertIsNone(dry_res["pre_restore_rel_path"])
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["gold"], 77777)

        restored_save = ws.restore_backup(rel_mut, dry_run=False)
        self.assertTrue(restored_save["restored"])
        self.assertEqual(restored_save["scope"], "save")
        self.assertEqual(restored_save["target_name"], "Save01.rvdata2")
        self.assertEqual(restored_save["backup_rel_path"], rel_mut)
        pre_rel = restored_save["pre_restore_rel_path"]
        self.assertIsNotNone(pre_rel)
        assert pre_rel is not None
        self.assertEqual(len(pre_rel.split("/")), 3)
        self.assertTrue(pre_rel.startswith("_versions/"))
        self.assertIn("_pre_restore/", pre_rel)
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["gold"], 1200)
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["actors"][0]["name"], "Luka")

        # 使用 3 段 pre_restore_rel_path 反向恢复回修改并洗名后的状态
        re_restored = ws.restore_backup(pre_rel, dry_run=False)
        self.assertTrue(re_restored["restored"])
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["gold"], 77777)
        self.assertEqual(ws.inspect_save("Save01.rvdata2")["actors"][0]["name"], "路卡")

        # 恢复 4 段 Data/_versions 备份
        restored_data = ws.restore_backup(rel_snd, dry_run=False)
        self.assertTrue(restored_data["restored"])
        self.assertEqual(restored_data["scope"], "data")
        self.assertTrue(restored_data["pre_restore_rel_path"].startswith("Data/_versions/"))
        self.assertFalse(ws.inspect_system_sounds()[0]["muted"])

    def test_root_save_backup_security_boundaries(self) -> None:
        """校验 3 段路径在非根目录模式被严拒，且根目录模式下穿越/别名/损坏/软链全部拦截。"""
        # 1. 当 save_dir != game_dir（标准 Save/ 模式）时，即使根目录伪造了 _versions/，3 段路径仍须抛 ValueError
        fake_root_ver = self.game_dir / "_versions" / "20260101_000000_fake"
        fake_root_ver.mkdir(parents=True, exist_ok=True)
        (fake_root_ver / "Save01.rvdata2").write_bytes(_build_standard_save_bytes())
        with self.assertRaises(ValueError):
            self.ws.restore_backup("_versions/20260101_000000_fake/Save01.rvdata2")

        # 2. 构造根目录存档工作区
        root_game = Path(self._tmp.name) / "RootSecurityGame"
        _build_synthetic_database(root_game / "Data")
        orig_save = _build_standard_save_bytes(gold=500)
        (root_game / "Save01.rvdata2").write_bytes(orig_save)
        ws_root = VxAceWorkspace(root_game)
        self.assertEqual(ws_root.save_dir, ws_root.game_dir)

        # 非法 3/4 段路径、别名 Save/_versions/...、路径穿越、绝对/盘符、隐藏目录全部拒
        bad_paths = [
            "",
            "   ",
            "Save/_versions/tag/Save01.rvdata2",
            "not_versions/tag/Save01.rvdata2",
            "_versions/tag/Save01.rvdata2 ",
            " _versions/tag/Save01.rvdata2",
            "_versions/.hidden/Save01.rvdata2",
            "_versions/../Save01.rvdata2",
            "_versions/tag/../Save01.rvdata2",
            "../_versions/tag/Save01.rvdata2",
            "_versions/a/b/Save01.rvdata2",
            "_versions/tag/Save01.json",
            "_versions/tag/Save01\x00.rvdata2",
            "/_versions/tag/Save01.rvdata2",
            "C:/_versions/tag/Save01.rvdata2",
            "_versions/Save01.rvdata2",
            "Data/System.rvdata2",
            "Other/_versions/tag/Save01.rvdata2",
        ]
        for bad in bad_paths:
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r} in root mode"):
                ws_root.restore_backup(bad)

        # 根目录模式下 inspect_save / mutate_save 仍严守单段文件名约束
        for bad_save in ("Data/System.rvdata2", "_versions/tag/Save01.rvdata2", "../Save01.rvdata2"):
            with self.assertRaises(ValueError, msg=f"Should reject save_name {bad_save!r}"):
                ws_root.inspect_save(bad_save)
            with self.assertRaises(ValueError, msg=f"Should reject mutate save_name {bad_save!r}"):
                ws_root.mutate_save(bad_save, {"gold": 1})

        # 合法 3 段格式但文件不存在 -> FileNotFoundError
        with self.assertRaises(FileNotFoundError):
            ws_root.restore_backup("_versions/20990101_000000_missing/Save01.rvdata2")

        # 损坏 Marshal 的 3 段备份 -> MarshalError 且绝不污染原存档
        corrupt_dir = root_game / "_versions" / "20260101_000000_corrupt"
        corrupt_dir.mkdir(parents=True, exist_ok=True)
        (corrupt_dir / "Save01.rvdata2").write_bytes(b"CORRUPT_ROOT_MARSHAL")
        with self.assertRaises(MarshalError):
            ws_root.restore_backup("_versions/20260101_000000_corrupt/Save01.rvdata2")
        self.assertEqual((root_game / "Save01.rvdata2").read_bytes(), orig_save)

        # 符号链接备份文件与 _versions 目录软链均须被 list_backups 跳过且被 restore_backup 拦截
        valid_dir = root_game / "_versions" / "20260101_000001_valid"
        valid_dir.mkdir(parents=True, exist_ok=True)
        (valid_dir / "Save01.rvdata2").write_bytes(orig_save)
        orig_is_symlink = Path.is_symlink

        def _fake_file_symlink(p: Path) -> bool:
            if p.name == "Save01.rvdata2" and "_versions" in p.parts:
                return True
            return orig_is_symlink(p)

        with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_file_symlink):
            listed = ws_root.list_backups()
            self.assertEqual([b for b in listed if "20260101_000001_valid" in b["backup_rel_path"]], [])
            with self.assertRaises(ValueError):
                ws_root.restore_backup("_versions/20260101_000001_valid/Save01.rvdata2")

        def _fake_versions_symlink(p: Path) -> bool:
            if p.name == "_versions":
                return True
            return orig_is_symlink(p)

        with patch.object(Path, "is_symlink", autospec=True, side_effect=_fake_versions_symlink):
            self.assertEqual(ws_root.list_backups(), [])
            with self.assertRaises(ValueError):
                ws_root.restore_backup("_versions/20260101_000001_valid/Save01.rvdata2")

    def test_cross_map_teleport_safety_and_same_map_shared_float_guard(self) -> None:
        """[P0-1] 跨地图预约传送、缺预约字段拒绝、非法方向修正、同地图坐标更新与共享 FLOAT 防护。"""
        # 1. 魔改存档缺少 @transferring/@new_map_id/@new_x/@new_y -> 跨地图传送必须报 VxAceError 拒绝
        no_tp_bytes = _build_standard_save_bytes(include_transfer_fields=False)
        (self.save_dir / "SaveNoTp.rvdata2").write_bytes(no_tp_bytes)
        with self.assertRaises(VxAceError):
            self.ws.mutate_save("SaveNoTp.rvdata2", {"teleport": {"map_id": 12, "x": 5, "y": 6}})
        self.assertEqual((self.save_dir / "SaveNoTp.rvdata2").read_bytes(), no_tp_bytes)

        # 2. 存在非法 @new_direction 时跨地图传送修正为 2，且绝不改动 Game_Map.@map_id
        (self.save_dir / "SaveBadDir.rvdata2").write_bytes(
            _build_standard_save_bytes(map_id=1, x=3, y=4, new_direction=99)
        )
        res_dir = self.ws.mutate_save(
            "SaveBadDir.rvdata2",
            {"teleport": {"map_id": 12, "x": 8, "y": 9}},
            dry_run=False,
        )
        self.assertTrue(res_dir["applied"])
        chunks_dir = parse_all_chunks((self.save_dir / "SaveBadDir.rvdata2").read_bytes())
        sec_dir = dict((k[1], v) for k, v in chunks_dir[1][1][1])
        self.assertEqual(unwrap_int(sec_dir["map"][2]["@map_id"], chunks_dir[1][2]), 1)
        self.assertEqual(unwrap_int(sec_dir["player"][2]["@new_direction"], chunks_dir[1][2]), 2)

        # 3. 同地图坐标调整：复位残留 @transferring，并安全同步更新独享 @real_x/@real_y FLOAT
        res_same = self.ws.mutate_save(
            "SaveBadDir.rvdata2",
            {"teleport": {"map_id": 1, "x": 14, "y": 19}},
            dry_run=False,
        )
        self.assertTrue(res_same["applied"])
        insp_same = self.ws.inspect_save("SaveBadDir.rvdata2")
        self.assertEqual(insp_same["map_id"], 1)
        self.assertIsNone(insp_same["pending_transfer"])
        self.assertEqual(insp_same["player"]["x"], 14)
        self.assertEqual(insp_same["player"]["y"], 19)
        chunks_same = parse_all_chunks((self.save_dir / "SaveBadDir.rvdata2").read_bytes())
        p_same = dict((k[1], v) for k, v in chunks_same[1][1][1])["player"]
        self.assertEqual(unwrap_bool(p_same[2]["@transferring"], chunks_same[1][2]), False)
        self.assertAlmostEqual(unwrap_float(p_same[2]["@real_x"], chunks_same[1][2]) or 0.0, 14.0)
        self.assertAlmostEqual(unwrap_float(p_same[2]["@real_y"], chunks_same[1][2]) or 0.0, 19.0)

        # 4. 同地图传送但 @real_x/@real_y 通过 LINK 共享同一 FLOAT -> 拒绝原地覆写
        shared_float_bytes = _build_standard_save_bytes(map_id=1, x=10, y=10, share_real_xy_float=True)
        (self.save_dir / "SaveSharedFloat.rvdata2").write_bytes(shared_float_bytes)
        with self.assertRaises(VxAceError):
            self.ws.mutate_save("SaveSharedFloat.rvdata2", {"teleport": {"map_id": 1, "x": 11, "y": 12}})
        self.assertEqual((self.save_dir / "SaveSharedFloat.rvdata2").read_bytes(), shared_float_bytes)

    def test_rgss3_31bit_fixnum_and_stat_upper_bounds(self) -> None:
        """[P0-3] RGSS3 31 位有符号 Fixnum 区间与 gold/hp/mp/level/count 上界校验。"""
        # 1. 合法边界值：variables 正负 31-bit 极值与 gold 上限均可安全落盘回读
        res_ok = self.ws.mutate_save(
            "Save01.rvdata2",
            {
                "gold": 999_999_999,
                "variables": {1: -(1 << 30), 2: (1 << 30) - 1},
                "actors": [{"actor_id": 1, "hp": 99_999_999, "mp": 99_999_999, "level": 9_999}],
                "inventory": [{"kind": "items", "item_id": 1, "count": 999_999}],
            },
            dry_run=False,
        )
        self.assertTrue(res_ok["applied"] and res_ok["verified"])
        after = self.ws.inspect_save("Save01.rvdata2")
        self.assertEqual(after["gold"], 999_999_999)
        var_map = {v["id"]: v["value"] for v in self.ws.query_variables("Save01.rvdata2")["items"]}
        self.assertEqual(var_map[1], -1_073_741_824)
        self.assertEqual(var_map[2], 1_073_741_823)

        # 2. 超界值全部抛 ValueError 拒绝
        bad_ops_list = [
            {"gold": 1_000_000_000},
            {"variables": {1: (1 << 30)}},
            {"variables": {1: -(1 << 30) - 1}},
            {"variables": {1: 0x7FFFFFFF}},
            {"actors": [{"actor_id": 1, "hp": 100_000_000}]},
            {"actors": [{"actor_id": 1, "mp": 100_000_000}]},
            {"actors": [{"actor_id": 1, "level": 10_000}]},
            {"inventory": [{"kind": "items", "item_id": 1, "count": 1_000_000}]},
            {"inventory": [{"kind": "items", "item_id": 100_001, "count": 1}]},
            {"teleport": {"map_id": (1 << 30), "x": 0, "y": 0}},
            {"teleport": {"map_id": 1, "x": (1 << 30), "y": 0}},
        ]
        for bad_ops in bad_ops_list:
            with self.assertRaises(ValueError, msg=f"Should reject out-of-range ops {bad_ops!r}"):
                self.ws.mutate_save("Save01.rvdata2", bad_ops, dry_run=True)

    def test_mutate_save_actor_name_shared_link_rejected(self) -> None:
        """[P0-4] mutate_save 修改共享 LINK 角色名时拒绝串改，且重复条目不可绕过计数。"""
        shared_bytes = _build_standard_save_bytes(with_shared_link_names=True)
        (self.save_dir / "SaveMutShare.rvdata2").write_bytes(shared_bytes)

        # 1. actor[1].@name 与外部 @cached_name_ref 共享 -> 单改与重复提交两次均须抛 VxAceError
        with self.assertRaises(VxAceError):
            self.ws.mutate_save("SaveMutShare.rvdata2", {"actors": [{"actor_id": 1, "name": "新名字"}]})
        with self.assertRaises(VxAceError):
            self.ws.mutate_save(
                "SaveMutShare.rvdata2",
                {"actors": [{"actor_id": 1, "name": "新名字"}, {"actor_id": 1, "name": "新名字"}]},
            )
        self.assertEqual((self.save_dir / "SaveMutShare.rvdata2").read_bytes(), shared_bytes)

        # 2. 两角色共享同一 STR：改不同目标名拒绝；同时改相同目标名且无外部引用则安全放行
        conflict_bytes = _build_standard_save_bytes(with_conflicting_link_names=True)
        (self.save_dir / "SaveMutTwo.rvdata2").write_bytes(conflict_bytes)
        with self.assertRaises(VxAceError):
            self.ws.mutate_save("SaveMutTwo.rvdata2", {"actors": [{"actor_id": 1, "name": "甲"}]})
        with self.assertRaises(VxAceError):
            self.ws.mutate_save(
                "SaveMutTwo.rvdata2",
                {"actors": [{"actor_id": 1, "name": "甲"}, {"actor_id": 2, "name": "乙"}]},
            )
        res_both = self.ws.mutate_save(
            "SaveMutTwo.rvdata2",
            {"actors": [{"actor_id": 1, "name": "同名"}, {"actor_id": 2, "name": "同名"}]},
            dry_run=False,
        )
        self.assertTrue(res_both["applied"])
        names = {a["actor_id"]: a["name"] for a in self.ws.inspect_save("SaveMutTwo.rvdata2")["actors"]}
        self.assertEqual(names[1], "同名")
        self.assertEqual(names[2], "同名")

    def test_resolve_save_and_data_path_blocks_symlinks_and_escapes(self) -> None:
        """[P0-5] _resolve_save_path 与 _resolve_data_path 严格拦截目录/文件软链与越界。"""
        orig_is_symlink = Path.is_symlink

        def _make_mock(target_name: str):
            def _fake(p: Path) -> bool:
                if p.name == target_name:
                    return True
                return orig_is_symlink(p)
            return _fake

        # 1. Save/ 目录软链或 Save01.rvdata2 软链均拦截
        for sym_target in ("Save", "Save01.rvdata2"):
            with patch.object(Path, "is_symlink", autospec=True, side_effect=_make_mock(sym_target)):
                with self.assertRaises(ValueError, msg=f"inspect_save should block symlink {sym_target}"):
                    self.ws.inspect_save("Save01.rvdata2")
                with self.assertRaises(ValueError, msg=f"mutate_save should block symlink {sym_target}"):
                    self.ws.mutate_save("Save01.rvdata2", {"gold": 1}, dry_run=True)

        # 2. Data/ 目录软链或 System.rvdata2 软链均拦截
        for sym_target in ("Data", "System.rvdata2"):
            with patch.object(Path, "is_symlink", autospec=True, side_effect=_make_mock(sym_target)):
                with self.assertRaises(ValueError, msg=f"inspect_system_sounds should block symlink {sym_target}"):
                    self.ws.inspect_system_sounds()
                with self.assertRaises(ValueError, msg=f"mutate_system_sounds should block symlink {sym_target}"):
                    self.ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=True)

        # 3. resolved_root 越界出 game_dir 拦截
        outside = Path(self._tmp.name) / "OutsideDir"
        outside.mkdir()
        with patch.object(Path, "resolve", autospec=True, side_effect=lambda p: outside if p == self.ws.save_dir else p):
            with self.assertRaises(ValueError):
                self.ws._resolve_save_path("Save01.rvdata2", must_exist=False)

    def test_switch_var_id_and_batch_oom_limits(self) -> None:
        """[P1-2] 开关与变量写入限制 ID <= 100_000 及单批 <= 500 防 OOM。"""
        # ID 越界（> 100_000 / 0 / bool / float）
        for bad_id in (0, -1, 100_001, 5_000_000, True, 1.5, "100001", " 1 "):
            with self.assertRaises(ValueError, msg=f"switch id {bad_id!r} should be rejected"):
                self.ws.mutate_save("Save01.rvdata2", {"switches": {bad_id: True}}, dry_run=True)
            with self.assertRaises(ValueError, msg=f"variable id {bad_id!r} should be rejected"):
                self.ws.mutate_save("Save01.rvdata2", {"variables": {bad_id: 1}}, dry_run=True)

        # 批量 > 500 拒绝
        too_many_sw = {i: True for i in range(1, 502)}
        too_many_var = {i: i for i in range(1, 502)}
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"switches": too_many_sw}, dry_run=True)
        with self.assertRaises(ValueError):
            self.ws.mutate_save("Save01.rvdata2", {"variables": too_many_var}, dry_run=True)

        # Hash 存储下 100_000 边界 ID 合法通过
        res_edge = self.ws.mutate_save(
            "Save02.rvdata2",
            {"switches": {100_000: True}, "variables": {100_000: -99}},
            dry_run=True,
        )
        self.assertTrue(res_edge["verified"] and res_edge["changed"])

    def test_root_versions_recovery_dataex_fallback_summary_resilience_and_section_score(self) -> None:
        """[P1-3 / P1-8 / P2-2 / P2-3] 根目录删档恢复、DataEx 无 :system 降级、坏 System 容错、chunk 择优与并发写名。"""
        # 1. [P1-3] 根目录存档修改产生 _versions 后误删全部根目录存档，重建工作区仍可识别 save_in_root=True 并恢复
        rec_game = Path(self._tmp.name) / "RootRecoveryGame"
        _build_synthetic_database(rec_game / "Data")
        orig_root_save = _build_standard_save_bytes(gold=4321)
        (rec_game / "Save01.rvdata2").write_bytes(orig_root_save)
        ws_rec1 = VxAceWorkspace(rec_game)
        mut_res = ws_rec1.mutate_save("Save01.rvdata2", {"gold": 9999}, dry_run=False)
        self.assertTrue(mut_res["applied"])
        # 模拟用户误删根目录全部 .rvdata2 存档
        (rec_game / "Save01.rvdata2").unlink()

        ws_rec2 = VxAceWorkspace(rec_game)
        self.assertEqual(ws_rec2.save_dir, ws_rec2.game_dir)
        s_rec = ws_rec2.summary()
        self.assertTrue(s_rec["save_in_root"])
        self.assertEqual(s_rec["save_count"], 0)
        bks = ws_rec2.list_backups()
        self.assertEqual(len(bks), 1)
        self.assertTrue(bks[0]["backup_rel_path"].startswith("_versions/"))
        restored = ws_rec2.restore_backup(bks[0]["backup_rel_path"], dry_run=False)
        self.assertTrue(restored["restored"])
        self.assertEqual(ws_rec2.inspect_save("Save01.rvdata2")["gold"], 4321)

        # 仅 Data/ 无 Save/ 且无 _versions/ 时保持 valid=False 且清晰暴露 data_valid / layout_status
        data_only = Path(self._tmp.name) / "DataOnlyStatusGame"
        _build_synthetic_database(data_only / "Data")
        s_do = VxAceWorkspace(data_only).summary()
        self.assertFalse(s_do["valid"])
        self.assertTrue(s_do["data_valid"])
        self.assertEqual(s_do["layout_status"], "data_only_no_saves")

        # 2. [P1-8] Data/DataEx.rvdata2 不含 :system 时优雅降级为 skipped_no_system_entry 并放行 System.rvdata2 写盘
        dx_custom_path = self.data_dir / "DataEx.rvdata2"
        dx_custom_bytes = dump_marshal({RubySymbol("custom_plugin_cache"): [1, 2, 3]})
        dx_custom_path.write_bytes(dx_custom_bytes)
        res_snd = self.ws.mutate_system_sounds([{"index": 0, "mute": True}], dry_run=False)
        self.assertTrue(res_snd["applied"])
        self.assertEqual(res_snd["dataex_sync"]["detected"], True)
        self.assertEqual(res_snd["dataex_sync"]["action"], "skipped_no_system_entry")
        self.assertEqual(dx_custom_path.read_bytes(), dx_custom_bytes)
        self.assertTrue(self.ws.inspect_system_sounds()[0]["muted"])
        dx_custom_path.unlink()

        # 3. [P2-3a] System.rvdata2 损坏时 summary() 捕获 MarshalError 不崩溃并照常列出存档
        bad_sys_game = Path(self._tmp.name) / "CorruptSystemGame"
        (bad_sys_game / "Data").mkdir(parents=True)
        (bad_sys_game / "Save").mkdir(parents=True)
        (bad_sys_game / "Data" / "System.rvdata2").write_bytes(b"BROKEN_SYSTEM_BYTES")
        (bad_sys_game / "Save" / "Save01.rvdata2").write_bytes(_build_standard_save_bytes())
        s_bad_sys = VxAceWorkspace(bad_sys_game).summary()
        self.assertTrue(s_bad_sys["valid"])
        self.assertEqual(s_bad_sys["game_title"], "")
        self.assertIn("system_error", s_bad_sys)
        self.assertEqual(s_bad_sys["save_count"], 1)

        # 4. [P2-3b] _locate_save_sections 按 marker 交集最大值择优选择主 contents_chunk
        base_chunks_bytes = _build_standard_save_bytes(gold=5555)
        trailing_ext_chunk = dump_marshal({RubySymbol("system"): RubyObject("CustomExt", {"@ver": 1})})
        (self.save_dir / "Save3Chunks.rvdata2").write_bytes(base_chunks_bytes + trailing_ext_chunk)
        insp_3 = self.ws.inspect_save("Save3Chunks.rvdata2")
        self.assertEqual(insp_3["chunks"], 3)
        self.assertEqual(insp_3["gold"], 5555)

        # 5. [P2-2] _atomic_write_bytes 临时文件名包含 PID 与 threading.get_ident()
        import os as _os

        from jizai_rpg.vxace import _atomic_write_bytes

        seen_tmp_names: list[str] = []
        real_replace = _os.replace

        def _capture_replace(src, dst):
            seen_tmp_names.append(Path(src).name)
            return real_replace(src, dst)

        out_file = Path(self._tmp.name) / "atomic_test.bin"
        with patch("jizai_rpg.vxace.os.replace", side_effect=_capture_replace):
            _atomic_write_bytes(out_file, b"hello")
        self.assertEqual(len(seen_tmp_names), 1)
        self.assertIn(f".{_os.getpid()}.{threading.get_ident()}.tmp", seen_tmp_names[0])
        self.assertEqual(out_file.read_bytes(), b"hello")


if __name__ == "__main__":
    unittest.main()
