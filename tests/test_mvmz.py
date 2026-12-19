"""RPG Maker MV / MZ CDP 语义适配器与 .jct.json 导出单元测试。"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import unittest
from typing import Any

from jizai_rpg.mvmz import (
    GOLD_MAX,
    JCT_FORMAT_VERSION,
    MvMzCdpAdapter,
    MvMzError,
    build_mvmz_jct_bundle,
)

try:
    from jizaihou.analyzer.jct_bundle import (
        export_jct_bundle,
        load_jct_bundle,
        rebind_bundle_to_table,
    )

    HAS_JIZAIHOU = True
except ImportError:  # pragma: no cover - 独立环境回退
    HAS_JIZAIHOU = False


def _extract_js_int(expr: str, var_name: str) -> int:
    match = re.search(rf"\bvar\s+{re.escape(var_name)}=(-?\d+);", expr)
    if not match:
        raise AssertionError(f"Missing integer var {var_name!r} in JS: {expr}")
    return int(match.group(1))


def _extract_js_nullable_int(expr: str, var_name: str) -> int | None:
    match = re.search(rf"\bvar\s+{re.escape(var_name)}=(null|-?\d+);", expr)
    if not match:
        raise AssertionError(f"Missing nullable int var {var_name!r} in JS: {expr}")
    raw = match.group(1)
    return None if raw == "null" else int(raw)


def _extract_js_bool(expr: str, var_name: str) -> bool:
    match = re.search(rf"\bvar\s+{re.escape(var_name)}=(true|false);", expr)
    if not match:
        raise AssertionError(f"Missing bool var {var_name!r} in JS: {expr}")
    return match.group(1) == "true"


def _extract_js_str(expr: str, var_name: str) -> str:
    match = re.search(rf'\bvar\s+{re.escape(var_name)}=("(?:\\.|[^"\\])*");', expr)
    if not match:
        raise AssertionError(f"Missing string var {var_name!r} in JS: {expr}")
    return json.loads(match.group(1))


class MockMvMzRuntime:
    """高保真纯 Python RPG Maker MV / MZ 运行时模拟器。

    校验每条生成 JS 表达式的结构、纯 ES5 兼容性与参数字面量，并忠实更新状态。
    """

    def __init__(
        self,
        *,
        engine_name: str = "MZ",
        engine_version: str = "1.8.0",
        scene_name: str = "Scene_Map",
        has_data_system: bool = True,
        has_game_objects: bool = True,
    ) -> None:
        self.engine_name = engine_name
        self.engine_version = engine_version
        self.scene_name = scene_name
        self.has_data_system = has_data_system
        self.has_game_objects = has_game_objects

        self.title = "星辉物语 MZ"
        self.gold = 1200
        self.max_gold = 99_999_999
        self.max_items = 99
        self.map_id = 1 if has_game_objects else 0
        self.player_x = 12
        self.player_y = 8
        self.move_speed = 4
        self.through = False
        self.encounter_enabled = True
        self.save_enabled = True
        self.menu_enabled = True

        self.maps: dict[int, dict[str, Any]] = {
            1: {"id": 1, "name": "王都广场", "parent_id": 0, "order": 1},
            2: {"id": 2, "name": "迷雾森林", "parent_id": 1, "order": 2},
            4: {"id": 4, "name": "魔王城正殿", "parent_id": 2, "order": 3},
        }
        self.catalog: dict[str, dict[int, dict[str, Any]]] = {
            "items": {
                1: {"id": 1, "name": "回复药水", "description": "恢复 500 点 HP", "price": 50, "icon_index": 176},
                2: {"id": 2, "name": "魔力药剂", "description": "恢复 100 点 MP", "price": 120, "icon_index": 177},
                3: {"id": 3, "name": "", "description": "", "price": 0, "icon_index": 0},
                5: {"id": 5, "name": "万能药", "description": "解除全部异常状态", "price": 300, "icon_index": 178},
            },
            "weapons": {
                1: {"id": 1, "name": "青铜长剑", "description": "新手战士之剑", "price": 200, "icon_index": 97},
                2: {"id": 2, "name": "星陨巨剑", "description": "传说双手大剑", "price": 9800, "icon_index": 98},
            },
            "armors": {
                1: {"id": 1, "name": "旅行皮甲", "description": "轻便护甲", "price": 150, "icon_index": 135},
                2: {"id": 2, "name": "圣光之盾", "description": "大幅提升防御", "price": 4500, "icon_index": 128},
            },
        }
        self.inventory: dict[str, dict[int, int]] = {
            "items": {1: 5, 5: 1},
            "weapons": {1: 1},
            "armors": {1: 2},
        }
        self.actors: dict[int, dict[str, Any]] = {
            1: {
                "actor_id": 1,
                "name": "艾莉亚",
                "nickname": "星之勇者",
                "level": 10,
                "hp": 320,
                "mhp": 500,
                "mp": 40,
                "mmp": 120,
                "tp": 25,
                "exp": 4200,
                "in_party": True,
            },
            2: {
                "actor_id": 2,
                "name": "雷欧",
                "nickname": "苍蓝骑士",
                "level": 9,
                "hp": 410,
                "mhp": 620,
                "mp": 15,
                "mmp": 60,
                "tp": 10,
                "exp": 3500,
                "in_party": True,
            },
            3: {
                "actor_id": 3,
                "name": "塞拉",
                "nickname": "候补法师",
                "level": 8,
                "hp": 220,
                "mhp": 310,
                "mp": 90,
                "mmp": 200,
                "tp": 0,
                "exp": 2800,
                "in_party": False,
            },
        }
        self.switch_names: dict[int, str] = {
            1: "序章完成",
            2: "开启传送门",
            3: "隐藏Boss击破",
            4: "调试模式",
            5: "通关标记",
        }
        self.switches: dict[int, bool] = {1: True, 2: False, 3: True, 4: False, 5: False}

        self.variable_names: dict[int, str] = {
            1: "好感度",
            2: "击杀计数",
            3: "任务阶段",
            4: "恶名值",
            5: "保留变量",
        }
        self.variables: dict[int, int] = {1: 80, 2: 0, 3: 3, 4: -15, 5: 0}

        self.history: list[str] = []
        self.gain_item_log: list[tuple[str, int, int]] = []
        self.transfer_log: list[tuple[int, int, int, int, int]] = []

    def eval_js(self, expr: str) -> dict[str, Any]:
        self.history.append(expr)
        # 静态检查：确保纯 ES5 IIFE，无可选链或空值合并
        if not (expr.startswith("(function(){") and expr.endswith("})()")):
            raise AssertionError(f"Expression must be ES5 IIFE: {expr[:80]}")
        if "?." in expr or "??" in expr:
            raise AssertionError(f"Non-ES5 operator detected in JS: {expr}")

        if "var targets=" in expr:
            tables = {**self.catalog, "actors": self.actors, "maps": self.maps,
                      "variables": self.variable_names, "switches": self.switch_names}
            for kind, target in json.loads(expr.split("var targets=")[1].split(";")[0]):
                if target not in tables[kind]:
                    return {"ok": False, "error": "Missing target"}
            return {"ok": True, "data": {}}
        if "rpgmaker_name:rmName" in expr:
            return self._handle_detect_engine()
        if "encounter_disabled:!encEnabled" in expr:
            return self._handle_overview()
        if "parent_id:Number(m.parentId" in expr:
            return self._handle_list_maps()
        if "$dataItems" in expr and "icon_index" in expr and "$gameParty" not in expr:
            return self._handle_list_catalog(expr, "items")
        if "$dataWeapons" in expr and "icon_index" in expr and "$gameParty" not in expr:
            return self._handle_list_catalog(expr, "weapons")
        if "$dataArmors" in expr and "icon_index" in expr and "$gameParty" not in expr:
            return self._handle_list_catalog(expr, "armors")
        if "collect($gameParty._items" in expr:
            return self._handle_list_inventory()
        if "function readExp(a)" in expr:
            return self._handle_list_actors()
        if "var onlyOn=" in expr:
            return self._handle_query_switches(expr)
        if "var nonZero=" in expr:
            return self._handle_query_variables(expr)
        if "field:'gold'" in expr:
            return self._handle_set_gold(expr)
        if "$gameParty.gainItem(dataObj,delta)" in expr:
            return self._handle_set_item(expr)
        if "actor.changeLevel(nextLevel,false)" in expr:
            return self._handle_set_actor_stats(expr)
        if "$gameSwitches.setValue(sid,nextVal)" in expr:
            return self._handle_set_switch(expr)
        if "$gameVariables.setValue(vid,nextVal)" in expr:
            return self._handle_set_variable(expr)
        if "$gamePlayer.reserveTransfer(mid,tx,ty,0,0)" in expr:
            return self._handle_teleport(expr)
        if "field:'through'" in expr:
            return self._handle_set_through(expr)
        if "field:'move_speed'" in expr:
            return self._handle_set_move_speed(expr)
        if "field:'encounter_disabled'" in expr:
            return self._handle_set_encounter_disabled(expr)
        if "field:'save_enabled'" in expr:
            return self._handle_set_save_enabled(expr)
        if "field:'menu_enabled'" in expr:
            return self._handle_set_menu_enabled(expr)
        if "a.recoverAll()" in expr:
            return self._handle_recover_all(expr)

        raise AssertionError(f"Unhandled JS expression in mock runtime: {expr}")

    def _handle_detect_engine(self) -> dict[str, Any]:
        detected = self.engine_name in ("MV", "MZ") or self.has_data_system
        engine = self.engine_name or ("MV/MZ" if self.has_data_system else "UNKNOWN")
        on_title = self.scene_name in ("Scene_Boot", "Scene_Title")
        in_game = self.has_game_objects and (not on_title) and self.map_id > 0
        return {
            "ok": True,
            "data": {
                "detected": detected,
                "engine": engine,
                "rpgmaker_name": self.engine_name,
                "rpgmaker_version": self.engine_version,
                "has_data_system": self.has_data_system,
                "has_game_objects": self.has_game_objects,
                "in_game": in_game,
                "scene": self.scene_name,
                "game_title": self.title if self.has_data_system else "",
            },
        }

    def _handle_overview(self) -> dict[str, Any]:
        if not self.has_game_objects:
            return {"ok": False, "error": "RPG Maker game objects are not initialized"}
        map_info = self.maps.get(self.map_id, {})
        return {
            "ok": True,
            "data": {
                "engine": self.engine_name or "UNKNOWN",
                "engine_version": self.engine_version,
                "title": self.title,
                "gold": self.gold,
                "map_id": self.map_id,
                "map_name": map_info.get("name", ""),
                "player": {
                    "x": self.player_x,
                    "y": self.player_y,
                    "move_speed": self.move_speed,
                    "through": self.through,
                },
                "system": {
                    "encounter_disabled": not self.encounter_enabled,
                    "save_enabled": self.save_enabled,
                    "menu_enabled": self.menu_enabled,
                },
            },
        }

    def _handle_list_maps(self) -> dict[str, Any]:
        return {
            "ok": True,
            "data": [dict(self.maps[k]) for k in sorted(self.maps)],
        }

    def _handle_list_catalog(self, expr: str, kind: str) -> dict[str, Any]:
        q = _extract_js_str(expr, "q")
        lim = _extract_js_int(expr, "lim")
        out: list[dict[str, Any]] = []
        for item_id in sorted(self.catalog[kind]):
            if len(out) >= lim:
                break
            entry = self.catalog[kind][item_id]
            name = entry["name"]
            desc = entry["description"]
            if not name and not desc:
                continue
            if q and q not in f"{name} {desc} {item_id}".lower():
                continue
            out.append({"kind": kind, **entry})
        return {"ok": True, "data": out}

    def _handle_list_inventory(self) -> dict[str, Any]:
        if not self.has_game_objects:
            return {"ok": False, "error": "$gameParty is not available"}
        result: dict[str, list[dict[str, Any]]] = {}
        for section in ("items", "weapons", "armors"):
            rows: list[dict[str, Any]] = []
            for item_id in sorted(self.inventory[section]):
                count = self.inventory[section][item_id]
                if count <= 0:
                    continue
                meta = self.catalog[section].get(item_id, {})
                rows.append(
                    {
                        "id": item_id,
                        "name": meta.get("name", ""),
                        "count": count,
                        "description": meta.get("description", ""),
                        "price": meta.get("price", 0),
                        "icon_index": meta.get("icon_index", 0),
                    }
                )
            result[section] = rows
        return {"ok": True, "data": result}

    def _handle_list_actors(self) -> dict[str, Any]:
        if not self.has_game_objects:
            return {"ok": False, "error": "$gameActors and $gameParty are not available"}
        return {
            "ok": True,
            "data": [dict(self.actors[aid]) for aid in sorted(self.actors)],
        }

    def _handle_query_switches(self, expr: str) -> dict[str, Any]:
        q = _extract_js_str(expr, "q")
        only_on = _extract_js_bool(expr, "onlyOn")
        off = _extract_js_int(expr, "off")
        lim = _extract_js_int(expr, "lim")
        max_id = max(max(self.switch_names, default=0), max(self.switches, default=0))
        matched: list[dict[str, Any]] = []
        for sid in range(1, max_id + 1):
            name = self.switch_names.get(sid, "")
            val = bool(self.switches.get(sid, False))
            if only_on and not val:
                continue
            if q and q not in f"{name} {sid}".lower():
                continue
            matched.append({"id": sid, "name": name, "value": val})
        return {
            "ok": True,
            "data": {
                "total": len(matched),
                "offset": off,
                "limit": lim,
                "max_id": max_id,
                "items": matched[off : off + lim],
            },
        }

    def _handle_query_variables(self, expr: str) -> dict[str, Any]:
        q = _extract_js_str(expr, "q")
        non_zero = _extract_js_bool(expr, "nonZero")
        off = _extract_js_int(expr, "off")
        lim = _extract_js_int(expr, "lim")
        max_id = max(max(self.variable_names, default=0), max(self.variables, default=0))
        matched: list[dict[str, Any]] = []
        for vid in range(1, max_id + 1):
            name = self.variable_names.get(vid, "")
            val = self.variables.get(vid, 0)
            if non_zero and val == 0:
                continue
            if q and q not in f"{name} {vid}".lower():
                continue
            matched.append({"id": vid, "name": name, "value": val})
        return {
            "ok": True,
            "data": {
                "total": len(matched),
                "offset": off,
                "limit": lim,
                "max_id": max_id,
                "items": matched[off : off + lim],
            },
        }

    def _check_in_game_guard(self, expr: str) -> dict[str, Any] | None:
        if "Scene_Boot" not in expr or "Scene_Title" not in expr or "$gameMap" not in expr:
            raise AssertionError(f"Write JS missing in-game guard: {expr[:120]}")
        if self.scene_name in ("Scene_Boot", "Scene_Title"):
            return {
                "ok": False,
                "error": (
                    f"Game is not in active gameplay (current scene: {self.scene_name}); "
                    "please load a save or start a game first"
                ),
            }
        if self.has_game_objects and self.map_id <= 0:
            return {
                "ok": False,
                "error": (
                    "Game is not in active gameplay (mapId is 0); "
                    "please load a save or start a game first"
                ),
            }
        return None

    def _handle_set_gold(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        target = _extract_js_int(expr, "target")
        before = self.gold
        # 模拟先 gainGold 限幅，再直接回写 _gold 覆盖超出 maxGold 的情形
        clamped = max(0, min(self.max_gold, before + (target - before)))
        self.gold = target if clamped != target else clamped
        return {"ok": True, "data": {"ok": True, "field": "gold", "before": before, "after": self.gold}}

    def _handle_set_item(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        item_id = _extract_js_int(expr, "itemId")
        target = _extract_js_int(expr, "target")
        if "$dataItems" in expr:
            kind = "items"
        elif "$dataWeapons" in expr:
            kind = "weapons"
        elif "$dataArmors" in expr:
            kind = "armors"
        else:
            raise AssertionError("Unknown item table in set_item JS")

        meta = self.catalog[kind].get(item_id)
        if not meta:
            return {"ok": False, "error": f"Item not found in database: {item_id}"}
        before = self.inventory[kind].get(item_id, 0)
        delta = target - before
        if delta != 0:
            self.gain_item_log.append((kind, item_id, delta))
            after = max(0, min(self.max_items, before + delta))
            if after > 0:
                self.inventory[kind][item_id] = after
            else:
                self.inventory[kind].pop(item_id, None)
        after = self.inventory[kind].get(item_id, 0)
        actual_delta = after - before
        return {
            "ok": True,
            "data": {
                "ok": True,
                "kind": kind,
                "item_id": item_id,
                "name": meta["name"],
                "before": before,
                "after": after,
                "requested": target,
                "delta": actual_delta,
                "clamped": after != target,
            },
        }

    def _handle_set_actor_stats(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        aid = _extract_js_int(expr, "aid")
        next_level = _extract_js_nullable_int(expr, "nextLevel")
        next_hp = _extract_js_nullable_int(expr, "nextHp")
        next_mp = _extract_js_nullable_int(expr, "nextMp")
        # 确认 JS 中先调用 changeLevel 再调用 setHp/setMp
        assert expr.index("changeLevel") < expr.index("setHp") < expr.index("setMp")

        actor = self.actors.get(aid)
        if not actor:
            return {"ok": False, "error": f"Actor not found: {aid}"}
        before = {"hp": actor["hp"], "mp": actor["mp"], "level": actor["level"]}
        if next_level is not None:
            actor["level"] = next_level
            actor["mhp"] = 300 + next_level * 20
            actor["mmp"] = 60 + next_level * 6
        if next_hp is not None:
            actor["hp"] = min(next_hp, actor["mhp"])
        if next_mp is not None:
            actor["mp"] = min(next_mp, actor["mmp"])
        after = {
            "hp": actor["hp"],
            "mp": actor["mp"],
            "level": actor["level"],
            "mhp": actor["mhp"],
            "mmp": actor["mmp"],
        }
        return {
            "ok": True,
            "data": {
                "ok": True,
                "actor_id": aid,
                "name": actor["name"],
                "before": before,
                "after": after,
            },
        }

    def _handle_set_switch(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        sid = _extract_js_int(expr, "sid")
        next_val = _extract_js_bool(expr, "nextVal")
        before = bool(self.switches.get(sid, False))
        self.switches[sid] = next_val
        return {
            "ok": True,
            "data": {
                "ok": True,
                "switch_id": sid,
                "name": self.switch_names.get(sid, ""),
                "before": before,
                "after": self.switches[sid],
            },
        }

    def _handle_set_variable(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        vid = _extract_js_int(expr, "vid")
        next_val = _extract_js_int(expr, "nextVal")
        before = self.variables.get(vid, 0)
        self.variables[vid] = next_val
        return {
            "ok": True,
            "data": {
                "ok": True,
                "var_id": vid,
                "name": self.variable_names.get(vid, ""),
                "before": before,
                "after": self.variables[vid],
            },
        }

    def _handle_teleport(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        mid = _extract_js_int(expr, "mid")
        tx = _extract_js_int(expr, "tx")
        ty = _extract_js_int(expr, "ty")
        if mid not in self.maps:
            return {"ok": False, "error": f"Map not found: {mid}"}
        before = {"map_id": self.map_id, "x": self.player_x, "y": self.player_y}
        self.transfer_log.append((mid, tx, ty, 0, 0))
        self.map_id = mid
        self.player_x = tx
        self.player_y = ty
        return {
            "ok": True,
            "data": {
                "ok": True,
                "before": before,
                "target": {"map_id": mid, "x": tx, "y": ty},
                "map_name": self.maps[mid]["name"],
            },
        }

    def _handle_set_through(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        next_val = _extract_js_bool(expr, "nextVal")
        before = self.through
        self.through = next_val
        return {"ok": True, "data": {"ok": True, "field": "through", "before": before, "after": self.through}}

    def _handle_set_move_speed(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        next_val = _extract_js_int(expr, "nextVal")
        before = self.move_speed
        self.move_speed = next_val
        return {"ok": True, "data": {"ok": True, "field": "move_speed", "before": before, "after": self.move_speed}}

    def _handle_set_encounter_disabled(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        disable_flag = _extract_js_bool(expr, "disableFlag")
        before_disabled = not self.encounter_enabled
        self.encounter_enabled = not disable_flag
        return {
            "ok": True,
            "data": {
                "ok": True,
                "field": "encounter_disabled",
                "before": before_disabled,
                "after": not self.encounter_enabled,
            },
        }

    def _handle_set_save_enabled(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        next_val = _extract_js_bool(expr, "nextVal")
        before = self.save_enabled
        self.save_enabled = next_val
        return {"ok": True, "data": {"ok": True, "field": "save_enabled", "before": before, "after": self.save_enabled}}

    def _handle_set_menu_enabled(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        next_val = _extract_js_bool(expr, "nextVal")
        before = self.menu_enabled
        self.menu_enabled = next_val
        return {"ok": True, "data": {"ok": True, "field": "menu_enabled", "before": before, "after": self.menu_enabled}}

    def _handle_recover_all(self, expr: str) -> dict[str, Any]:
        blocked = self._check_in_game_guard(expr)
        if blocked is not None:
            return blocked
        recovered: list[dict[str, Any]] = []
        for aid in sorted(self.actors):
            actor = self.actors[aid]
            if not actor["in_party"]:
                continue
            actor["hp"] = actor["mhp"]
            actor["mp"] = actor["mmp"]
            recovered.append(
                {
                    "actor_id": aid,
                    "name": actor["name"],
                    "hp": actor["hp"],
                    "mhp": actor["mhp"],
                    "mp": actor["mp"],
                    "mmp": actor["mmp"],
                }
            )
        return {
            "ok": True,
            "data": {"ok": True, "recovered_count": len(recovered), "actors": recovered},
        }


class TestMvMzCdpAdapterReadOnly(unittest.TestCase):
    def setUp(self) -> None:
        self.rt = MockMvMzRuntime()
        self.adapter = MvMzCdpAdapter(self.rt.eval_js)

    def test_detect_engine_states(self) -> None:
        mz = self.adapter.detect_engine()
        self.assertTrue(mz["detected"])
        self.assertEqual(mz["engine"], "MZ")
        self.assertEqual(mz["rpgmaker_name"], "MZ")
        self.assertEqual(mz["rpgmaker_version"], "1.8.0")
        self.assertTrue(mz["has_data_system"])
        self.assertTrue(mz["has_game_objects"])
        self.assertTrue(mz["in_game"])
        self.assertEqual(mz["scene"], "Scene_Map")
        self.assertEqual(mz["game_title"], "星辉物语 MZ")

        # 标题画面不应误判为局内
        mv_title = MvMzCdpAdapter(
            MockMvMzRuntime(
                engine_name="MV",
                engine_version="1.6.2",
                scene_name="Scene_Title",
                has_game_objects=False,
            ).eval_js
        ).detect_engine()
        self.assertTrue(mv_title["detected"])
        self.assertEqual(mv_title["engine"], "MV")
        self.assertFalse(mv_title["in_game"])

        # 非 RPG Maker 页面
        non_rm = MvMzCdpAdapter(
            MockMvMzRuntime(
                engine_name="",
                engine_version="",
                scene_name="",
                has_data_system=False,
                has_game_objects=False,
            ).eval_js
        ).detect_engine()
        self.assertFalse(non_rm["detected"])
        self.assertEqual(non_rm["engine"], "UNKNOWN")
        self.assertFalse(non_rm["in_game"])

    def test_get_overview(self) -> None:
        ov = self.adapter.get_overview()
        self.assertEqual(ov["engine"], "MZ")
        self.assertEqual(ov["title"], "星辉物语 MZ")
        self.assertEqual(ov["gold"], 1200)
        self.assertEqual(ov["map_id"], 1)
        self.assertEqual(ov["map_name"], "王都广场")
        self.assertEqual(ov["player"], {"x": 12, "y": 8, "move_speed": 4, "through": False})
        self.assertEqual(
            ov["system"],
            {"encounter_disabled": False, "save_enabled": True, "menu_enabled": True},
        )

    def test_list_maps(self) -> None:
        maps = self.adapter.list_maps()
        self.assertEqual([m["id"] for m in maps], [1, 2, 4])
        self.assertEqual(maps[2]["name"], "魔王城正殿")
        self.assertEqual(maps[2]["parent_id"], 2)

    def test_list_catalog_filtering_and_limits(self) -> None:
        # 空白占位条目 ID=3 应自动过滤
        items = self.adapter.list_catalog("items")
        self.assertEqual([i["id"] for i in items], [1, 2, 5])
        self.assertTrue(all(i["kind"] == "items" for i in items))

        filtered = self.adapter.list_catalog("items", query="MP")
        self.assertEqual([i["id"] for i in filtered], [2])

        limited = self.adapter.list_catalog("items", limit=2)
        self.assertEqual(len(limited), 2)

        weapons = self.adapter.list_catalog("weapons", query="星陨")
        self.assertEqual(len(weapons), 1)
        self.assertEqual(weapons[0]["name"], "星陨巨剑")

        armors = self.adapter.list_catalog("armors")
        self.assertEqual([a["id"] for a in armors], [1, 2])

    def test_list_inventory_and_actors(self) -> None:
        inv = self.adapter.list_inventory()
        self.assertEqual(set(inv.keys()), {"items", "weapons", "armors"})
        self.assertEqual(inv["items"][0]["name"], "回复药水")
        self.assertEqual(inv["items"][0]["count"], 5)
        self.assertEqual(inv["weapons"][0]["name"], "青铜长剑")
        self.assertEqual(inv["armors"][0]["count"], 2)

        actors = self.adapter.list_actors()
        self.assertEqual([a["actor_id"] for a in actors], [1, 2, 3])
        required_keys = {
            "actor_id",
            "name",
            "nickname",
            "level",
            "hp",
            "mhp",
            "mp",
            "mmp",
            "tp",
            "exp",
            "in_party",
        }
        for actor in actors:
            self.assertTrue(required_keys.issubset(actor.keys()))
        self.assertTrue(actors[0]["in_party"])
        self.assertFalse(actors[2]["in_party"])

    def test_query_switches_and_variables_pagination(self) -> None:
        all_sw = self.adapter.query_switches(offset=1, limit=2)
        self.assertEqual(all_sw["total"], 5)
        self.assertEqual(all_sw["offset"], 1)
        self.assertEqual(all_sw["limit"], 2)
        self.assertEqual([s["id"] for s in all_sw["items"]], [2, 3])

        on_sw = self.adapter.query_switches(only_on=True)
        self.assertEqual(on_sw["total"], 2)
        self.assertEqual([s["id"] for s in on_sw["items"]], [1, 3])

        q_sw = self.adapter.query_switches(query="boss")
        self.assertEqual([s["id"] for s in q_sw["items"]], [3])

        nz_var = self.adapter.query_variables(non_zero=True)
        self.assertEqual(nz_var["total"], 3)
        self.assertEqual([v["id"] for v in nz_var["items"]], [1, 3, 4])
        self.assertEqual(nz_var["items"][2]["value"], -15)

        paged_var = self.adapter.query_variables(non_zero=True, offset=1, limit=1)
        self.assertEqual(paged_var["total"], 3)
        self.assertEqual([v["id"] for v in paged_var["items"]], [3])

        q_var = self.adapter.query_variables(query="好感")
        self.assertEqual([v["id"] for v in q_var["items"]], [1])


class TestMvMzCdpAdapterWritesAndBatch(unittest.TestCase):
    def setUp(self) -> None:
        self.rt = MockMvMzRuntime()
        self.adapter = MvMzCdpAdapter(self.rt.eval_js)

    def test_individual_write_methods(self) -> None:
        # 金币（包含上限边界 999_999_999）
        g1 = self.adapter.set_gold(50_000)
        self.assertEqual(g1, {"ok": True, "field": "gold", "before": 1200, "after": 50_000})
        g2 = self.adapter.set_gold(GOLD_MAX)
        self.assertEqual(g2["after"], GOLD_MAX)

        # 物品增减与清零（校验通过 delta 调用 gainItem）
        i1 = self.adapter.set_item("items", 1, 20)
        self.assertEqual(i1["before"], 5)
        self.assertEqual(i1["after"], 20)
        self.assertEqual(i1["delta"], 15)
        self.assertEqual(self.rt.gain_item_log[-1], ("items", 1, 15))

        i2 = self.adapter.set_item("items", 1, 0)
        self.assertEqual(i2["after"], 0)
        self.assertEqual(i2["delta"], -20)
        self.assertNotIn(1, self.rt.inventory["items"])

        w1 = self.adapter.set_item("weapons", 2, 3)
        self.assertEqual(w1["after"], 3)
        self.assertEqual(w1["name"], "星陨巨剑")

        # 角色属性（先升级再设 HP/MP）
        a1 = self.adapter.set_actor_stats(1, level=50, hp=999, mp=250)
        self.assertEqual(a1["before"], {"hp": 320, "mp": 40, "level": 10})
        self.assertEqual(a1["after"]["level"], 50)
        self.assertEqual(a1["after"]["hp"], 999)
        self.assertEqual(a1["after"]["mp"], 250)

        # 开关与变量（含负数）
        sw = self.adapter.set_switch(2, True)
        self.assertEqual(sw["before"], False)
        self.assertEqual(sw["after"], True)
        vr = self.adapter.set_variable(4, -999)
        self.assertEqual(vr["before"], -15)
        self.assertEqual(vr["after"], -999)

        # 传送
        tp = self.adapter.teleport(4, 15, 22)
        self.assertEqual(tp["before"], {"map_id": 1, "x": 12, "y": 8})
        self.assertEqual(tp["target"], {"map_id": 4, "x": 15, "y": 22})
        self.assertEqual(tp["map_name"], "魔王城正殿")
        self.assertEqual(self.rt.transfer_log[-1], (4, 15, 22, 0, 0))

        # 穿墙 / 移速 / 无遇敌 / 存盘与菜单开关
        th = self.adapter.set_through(True)
        self.assertEqual(th, {"ok": True, "field": "through", "before": False, "after": True})
        sp = self.adapter.set_move_speed(6)
        self.assertEqual(sp, {"ok": True, "field": "move_speed", "before": 4, "after": 6})
        enc = self.adapter.set_encounter_disabled(True)
        self.assertEqual(enc, {"ok": True, "field": "encounter_disabled", "before": False, "after": True})
        sv = self.adapter.set_save_enabled(False)
        self.assertEqual(sv["after"], False)
        mn = self.adapter.set_menu_enabled(False)
        self.assertEqual(mn["after"], False)

        ov = self.adapter.get_overview()
        self.assertTrue(ov["player"]["through"])
        self.assertEqual(ov["player"]["move_speed"], 6)
        self.assertTrue(ov["system"]["encounter_disabled"])
        self.assertFalse(ov["system"]["save_enabled"])
        self.assertFalse(ov["system"]["menu_enabled"])

        # 全队恢复
        rec = self.adapter.recover_all()
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["recovered_count"], 2)
        for actor in rec["actors"]:
            self.assertEqual(actor["hp"], actor["mhp"])
            self.assertEqual(actor["mp"], actor["mmp"])

    def test_apply_mutations_dry_run_and_apply(self) -> None:
        ops = {
            "gold": 88_888,
            "move_speed": 5,
            "through": True,
            "encounter_disabled": True,
            "save_enabled": True,
            "menu_enabled": True,
            "teleport": {"map_id": 2, "x": 7, "y": 9},
            "switches": {"2": True, 1: False},
            "variables": {"2": 777, 4: -42},
            "actors": [{"actor_id": 2, "level": 30, "hp": 800, "mp": 150}],
            "inventory": [{"kind": "armors", "item_id": 2, "count": 4}],
            "recover_all": True,
        }

        # dry_run=True 不触发任何 eval_fn 调用，也不改变游戏状态
        preview = self.adapter.apply_mutations(ops, dry_run=True)
        self.assertTrue(preview["ok"])
        self.assertTrue(preview["dry_run"])
        self.assertEqual(preview["applied"], [])
        self.assertEqual(preview["count"], len(preview["planned"]))
        self.assertEqual(len(self.rt.history), 0)
        self.assertEqual(self.rt.gold, 1200)

        # dry_run=False 完整生效
        applied = self.adapter.apply_mutations(ops, dry_run=False)
        self.assertTrue(applied["ok"])
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["count"], len(preview["planned"]))
        self.assertEqual(self.rt.gold, 88_888)
        self.assertEqual(self.rt.move_speed, 5)
        self.assertTrue(self.rt.through)
        self.assertFalse(self.rt.encounter_enabled)
        self.assertEqual((self.rt.map_id, self.rt.player_x, self.rt.player_y), (2, 7, 9))
        self.assertEqual(self.rt.switches[1], False)
        self.assertEqual(self.rt.switches[2], True)
        self.assertEqual(self.rt.variables[2], 777)
        self.assertEqual(self.rt.variables[4], -42)
        self.assertEqual(self.rt.inventory["armors"][2], 4)
        self.assertEqual(self.rt.actors[2]["level"], 30)
        # recover_all 在末尾执行，全队应满血满蓝
        self.assertEqual(self.rt.actors[2]["hp"], self.rt.actors[2]["mhp"])

    def test_preflight_missing_targets_before_gold(self):
        for op in [{"inventory": [{"kind": k, "item_id": 999, "count": 1}]}
                   for k in ("items", "weapons", "armors")] + [
                       {"actors": [{"actor_id": 999, "hp": 5}]},
                       {"teleport": {"map_id": 999, "x": 1, "y": 2}}]:
            with self.subTest(op=op), self.assertRaises(MvMzError):
                self.adapter.apply_mutations({"gold": 44, **op})
            self.assertEqual(self.rt.gold, 1200)

    def test_batch_partial_receipt(self):
        from unittest.mock import patch
        with patch.object(self.adapter, "set_move_speed", side_effect=MvMzError("runtime failed")):
            result = self.adapter.apply_mutations({"gold": 44, "move_speed": 5, "through": True})
        self.assertFalse(result["ok"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["failed"]["op"], "set_move_speed")
        self.assertEqual([s["op"] for s in result["applied"]], ["set_gold"])
        self.assertFalse(self.rt.through)

    def test_apply_mutations_validation_is_all_or_nothing(self) -> None:
        # 前半合法、后半非法时应在执行前直接拒绝（0 次 eval 调用）
        with self.assertRaises(MvMzError):
            self.adapter.apply_mutations({"gold": 9999, "move_speed": 99}, dry_run=False)
        self.assertEqual(len(self.rt.history), 0)
        self.assertEqual(self.rt.gold, 1200)

    def test_set_item_reports_actual_delta_requested_and_clamped_flag(self) -> None:
        # 未超 max_items=99 时 clamped=False
        ok_res = self.adapter.set_item("items", 1, 20)
        self.assertEqual(ok_res["before"], 5)
        self.assertEqual(ok_res["after"], 20)
        self.assertEqual(ok_res["requested"], 20)
        self.assertEqual(ok_res["delta"], 15)
        self.assertFalse(ok_res["clamped"])

        # 超过 max_items=99 时返回真实差值 delta = after - before 且 clamped=True
        clamped_res = self.adapter.set_item("items", 1, 500)
        self.assertEqual(clamped_res["before"], 20)
        self.assertEqual(clamped_res["after"], 99)
        self.assertEqual(clamped_res["requested"], 500)
        self.assertEqual(clamped_res["delta"], 79)
        self.assertTrue(clamped_res["clamped"])

    def test_write_operations_blocked_on_title_boot_or_map_zero(self) -> None:
        for scene_name, map_id in (
            ("Scene_Title", 1),
            ("Scene_Boot", 1),
            ("Scene_Map", 0),
        ):
            rt = MockMvMzRuntime(scene_name=scene_name)
            rt.map_id = map_id
            adapter = MvMzCdpAdapter(rt.eval_js)
            write_calls = [
                lambda a=adapter: a.set_gold(9999),
                lambda a=adapter: a.set_item("items", 1, 10),
                lambda a=adapter: a.set_actor_stats(1, hp=100),
                lambda a=adapter: a.set_switch(2, True),
                lambda a=adapter: a.set_variable(2, 42),
                lambda a=adapter: a.teleport(2, 3, 4),
                lambda a=adapter: a.set_through(True),
                lambda a=adapter: a.set_move_speed(6),
                lambda a=adapter: a.set_encounter_disabled(True),
                lambda a=adapter: a.set_save_enabled(False),
                lambda a=adapter: a.set_menu_enabled(False),
                lambda a=adapter: a.recover_all(),
                lambda a=adapter: a.apply_mutations({"gold": 9999}, dry_run=False),
            ]
            for fn in write_calls:
                with self.assertRaisesRegex(MvMzError, "not in active gameplay"):
                    fn()
            self.assertEqual(rt.gold, 1200)
            self.assertEqual(rt.switches[2], False)
            self.assertEqual(rt.variables[2], 0)

    @unittest.skipUnless(shutil.which("node"), "node runtime is required for real JS VM verification")
    def test_real_js_vm_variable_sanitization_in_game_guard_and_set_item_clamp(self) -> None:
        """直接将生成的 ES5 IIFE 喂入真实 Node.js vm 沙箱，实证清洗、局内守卫与限幅差值。"""
        captured: list[str] = []

        def _capture_expr(fn: Any) -> str:
            captured.clear()
            adapter = MvMzCdpAdapter(lambda expr: (captured.append(expr), {"ok": True, "data": {}})[1])
            try:
                fn(adapter)
            except Exception:
                pass
            self.assertEqual(len(captured), 1)
            return captured[0]

        expr_preflight = _capture_expr(lambda a: a._preflight_targets([
            {"op": "set_item", "kind": "items", "item_id": 1},
            {"op": "set_actor_stats", "actor_id": 2},
        ]))
        expr_qvars = _capture_expr(lambda a: a.query_variables(non_zero=False, offset=0, limit=50))
        expr_set_var = _capture_expr(lambda a: a.set_variable(4, 77))
        expr_set_gold = _capture_expr(lambda a: a.set_gold(5000))
        expr_set_item = _capture_expr(lambda a: a.set_item("items", 1, 500))
        expr_recover = _capture_expr(lambda a: a.recover_all())

        node_script = r"""
const vm = require("vm");
const payload = JSON.parse(process.argv[1]);

function runInSandbox(ctx, expr) {
  const res = vm.runInNewContext(expr, ctx);
  // 模拟 CDP returnByValue JSON 严格序列化
  return JSON.parse(JSON.stringify(res));
}

// 1. 变量清洗：NaN / Infinity / -Infinity / 循环引用 / 复杂对象 / 函数 / BigInt / null / 标量
const cyc = { name: "loop" };
cyc.self = cyc;
const rawVars = [
  null,
  42,
  "hello",
  true,
  cyc,
  NaN,
  Infinity,
  -Infinity,
  { k: 1, nested: [2, 3] },
  function secretFn() {},
  BigInt("9007199254740993"),
  null,
];
const varCtx = {
  $dataSystem: { variables: ["", "Num", "Str", "Bool", "Cycle", "NotNum", "Inf", "NegInf", "Obj", "Fn", "Big", "Nil"] },
  $gameVariables: {
    _data: rawVars,
    value(i) { return this._data[i]; },
    setValue(i, v) { this._data[i] = v; },
  },
};
const qRes = runInSandbox(varCtx, payload.qvars);
const setVarFromCycle = runInSandbox(varCtx, payload.setVar);

// 2. 局内写保护：Scene_Title / Scene_Boot / mapId=0 必须拒写
function Scene_Title() {}
function Scene_Boot() {}
function Scene_Map() {}

const titleCtx = {
  SceneManager: { _scene: new Scene_Title() },
  $gameMap: { mapId() { return 1; } },
  $gameParty: { _gold: 100, gold() { return this._gold; }, gainGold(d) { this._gold += d; } },
};
const titleRes = runInSandbox(titleCtx, payload.setGold);

const bootCtx = {
  SceneManager: { _scene: new Scene_Boot() },
  $gameMap: { _mapId: 1 },
  $gameParty: { _gold: 100, allMembers() { return []; } },
};
const bootRes = runInSandbox(bootCtx, payload.recover);

const mapZeroCtx = {
  SceneManager: { _scene: new Scene_Map() },
  $gameMap: { mapId() { return 0; } },
  $gameParty: { _gold: 100, gold() { return this._gold; }, gainGold(d) { this._gold += d; } },
};
const mapZeroRes = runInSandbox(mapZeroCtx, payload.setGold);

// 3. 无 SceneManager 且无 $gameMap 的极简单测 stub 兼容放行
const stubCtx = {
  $gameParty: { _gold: 100, gold() { return this._gold; }, gainGold(d) { this._gold += d; } },
};
const stubRes = runInSandbox(stubCtx, payload.setGold);

// 4. 局内 set_item 限幅（maxItems=99）返回真实 delta=94 与 clamped=true
const gameCtx = {
  SceneManager: { _scene: new Scene_Map() },
  $gameMap: { mapId() { return 2; } },
  $dataItems: [null, { id: 1, name: "Potion" }],
  $gameParty: {
    _items: { 1: 5 },
    numItems(item) { return this._items[item.id] || 0; },
    gainItem(item, delta) {
      const next = Math.max(0, Math.min(99, (this._items[item.id] || 0) + delta));
      this._items[item.id] = next;
    },
  },
};
const invalid = runInSandbox(gameCtx, payload.preflight);
if (invalid.ok || !invalid.error.includes('actors #2')) throw new Error('missing actor accepted');
gameCtx.$dataActors = [null, null, {id: 2}];
if (!runInSandbox(gameCtx, payload.preflight).ok) throw new Error('valid targets rejected');
const clampRes = runInSandbox(gameCtx, payload.setItem);

console.log(JSON.stringify({ qRes, setVarFromCycle, titleRes, bootRes, mapZeroRes, stubRes, clampRes }));
"""
        proc = subprocess.run(
            [
                "node",
                "-e",
                node_script,
                json.dumps(
                    {
                        "preflight": expr_preflight,
                        "qvars": expr_qvars,
                        "setVar": expr_set_var,
                        "setGold": expr_set_gold,
                        "setItem": expr_set_item,
                        "recover": expr_recover,
                    }
                ),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node failed:\n{proc.stderr}")
        out = json.loads(proc.stdout)

        # 1. query_variables 安全清洗断言
        self.assertTrue(out["qRes"]["ok"])
        items_by_id = {it["id"]: it["value"] for it in out["qRes"]["data"]["items"]}
        self.assertEqual(items_by_id[1], 42)
        self.assertEqual(items_by_id[2], "hello")
        self.assertIs(items_by_id[3], True)
        self.assertIsInstance(items_by_id[4], str)  # 循环引用对象 -> 安全字符串摘要
        self.assertEqual(items_by_id[5], "NaN")
        self.assertEqual(items_by_id[6], "Infinity")
        self.assertEqual(items_by_id[7], "-Infinity")
        self.assertEqual(items_by_id[8], '{"k":1,"nested":[2,3]}')
        self.assertEqual(items_by_id[9], "[Function]")
        self.assertEqual(items_by_id[10], "9007199254740993")
        self.assertIsNone(items_by_id[11])

        # set_variable 覆写原循环对象变量也安全序列化 before
        self.assertTrue(out["setVarFromCycle"]["ok"])
        self.assertIsInstance(out["setVarFromCycle"]["data"]["before"], str)
        self.assertEqual(out["setVarFromCycle"]["data"]["after"], 77)

        # 2. 局内写保护
        self.assertFalse(out["titleRes"]["ok"])
        self.assertIn("Scene_Title", out["titleRes"]["error"])
        self.assertFalse(out["bootRes"]["ok"])
        self.assertIn("Scene_Boot", out["bootRes"]["error"])
        self.assertFalse(out["mapZeroRes"]["ok"])
        self.assertIn("mapId is 0", out["mapZeroRes"]["error"])

        # 3. 无 SceneManager 极简 stub 放行
        self.assertTrue(out["stubRes"]["ok"])
        self.assertEqual(out["stubRes"]["data"]["after"], 5000)

        # 4. set_item 限幅返回真实差值与 clamped 标记
        self.assertTrue(out["clampRes"]["ok"])
        cd = out["clampRes"]["data"]
        self.assertEqual(cd["before"], 5)
        self.assertEqual(cd["after"], 99)
        self.assertEqual(cd["requested"], 500)
        self.assertEqual(cd["delta"], 94)
        self.assertTrue(cd["clamped"])


class TestMvMzValidationAndInjectionDefense(unittest.TestCase):
    def setUp(self) -> None:
        self.rt = MockMvMzRuntime()
        self.adapter = MvMzCdpAdapter(self.rt.eval_js)

    def test_eval_fn_error_handling_and_raw_stub_compat(self) -> None:
        with self.assertRaises(MvMzError):
            MvMzCdpAdapter("not_callable")  # type: ignore[arg-type]

        def boom(_expr: str) -> Any:
            raise RuntimeError("socket closed")

        with self.assertRaisesRegex(MvMzError, "socket closed"):
            MvMzCdpAdapter(boom).detect_engine()

        with self.assertRaises(MvMzError):
            MvMzCdpAdapter(lambda _expr: None).detect_engine()

        with self.assertRaisesRegex(MvMzError, "custom runtime error"):
            MvMzCdpAdapter(lambda _expr: {"ok": False, "error": "custom runtime error"}).detect_engine()

        # 兼容极简测试桩直接返回裸 dict（不包 ok/data）
        stub = MvMzCdpAdapter(lambda _expr: {"detected": True, "engine": "MZ", "in_game": True})
        self.assertEqual(stub.detect_engine()["engine"], "MZ")

    def test_reject_bool_as_int_and_invalid_ranges(self) -> None:
        invalid_calls = [
            lambda: self.adapter.set_gold(True),  # type: ignore[arg-type]
            lambda: self.adapter.set_gold(-1),
            lambda: self.adapter.set_gold(GOLD_MAX + 1),
            lambda: self.adapter.set_gold("100"),  # type: ignore[arg-type]
            lambda: self.adapter.set_move_speed(False),  # type: ignore[arg-type]
            lambda: self.adapter.set_move_speed(0),
            lambda: self.adapter.set_move_speed(7),
            lambda: self.adapter.set_through(1),  # type: ignore[arg-type]
            lambda: self.adapter.set_encounter_disabled("true"),  # type: ignore[arg-type]
            lambda: self.adapter.set_switch(0, True),
            lambda: self.adapter.set_switch(1, 1),  # type: ignore[arg-type]
            lambda: self.adapter.set_variable(0, 10),
            lambda: self.adapter.set_variable(1, True),  # type: ignore[arg-type]
            lambda: self.adapter.set_item("items", 0, 1),
            lambda: self.adapter.set_item("items", 1, -1),
            lambda: self.adapter.set_item("items", True, 1),  # type: ignore[arg-type]
            lambda: self.adapter.set_actor_stats(1),
            lambda: self.adapter.set_actor_stats(1, level=0),
            lambda: self.adapter.set_actor_stats(1, level=1000),
            lambda: self.adapter.set_actor_stats(1, hp=-5),
            lambda: self.adapter.teleport(0, 1, 1),
            lambda: self.adapter.teleport(1, -1, 1),
            lambda: self.adapter.list_catalog("items", limit=True),  # type: ignore[arg-type]
            lambda: self.adapter.query_switches(offset=False),  # type: ignore[arg-type]
            lambda: self.adapter.query_variables(limit=0),
        ]
        for fn in invalid_calls:
            with self.assertRaises(MvMzError):
                fn()
        # 全部应在参数阶段拦截，未向 CDP 发出任何表达式
        self.assertEqual(len(self.rt.history), 0)

    def test_reject_js_injection_vectors(self) -> None:
        injection_calls = [
            lambda: self.adapter.list_catalog("items]; process.exit(1); //"),
            lambda: self.adapter.set_item("__proto__", 1, 1),
            lambda: self.adapter.apply_mutations({"__proto__": 1}),
            lambda: self.adapter.apply_mutations({"eval": "alert(1)"}),
            lambda: self.adapter.apply_mutations({"switches": {"1; alert(1)": True}}),
            lambda: self.adapter.apply_mutations({"switches": {"0": True}}),
            lambda: self.adapter.apply_mutations({"variables": {"1+1": 5}}),
            lambda: self.adapter.apply_mutations({"teleport": {"map_id": 1, "x": 1, "y": 1, "evil": 1}}),
            lambda: self.adapter.apply_mutations({"actors": [{"actor_id": 1, "hp": 10, "js": "x"}]}),
            lambda: self.adapter.apply_mutations({"inventory": [{"kind": "items", "item_id": 1, "count": 1, "x": 1}]}),
            lambda: self.adapter.list_catalog("items", query="bad\x00nul"),
        ]
        for fn in injection_calls:
            with self.assertRaises(MvMzError):
                fn()
        self.assertEqual(len(self.rt.history), 0)

    def test_query_string_with_quotes_and_line_separators_is_safely_escaped(self) -> None:
        payload = '"); process.exit(1); //\n\u2028\u2029tail'
        res = self.adapter.list_catalog("items", query=payload)
        self.assertEqual(res, [])
        generated = self.rt.history[-1]
        # json.dumps(..., ensure_ascii=True) 会把双引号与行分隔符完全转义，绝不出现裸换行或裸 \u2028
        self.assertNotIn("\n", generated)
        self.assertNotIn("\u2028", generated)
        self.assertNotIn("\u2029", generated)
        self.assertIn(r'\"', generated)
        self.assertIn(r"\u2028", generated)
        self.assertIn(r"\u2029", generated)

    def test_runtime_not_found_errors_raise_mvmz_error(self) -> None:
        with self.assertRaisesRegex(MvMzError, "Item not found"):
            self.adapter.set_item("items", 999, 5)
        with self.assertRaisesRegex(MvMzError, "Actor not found"):
            self.adapter.set_actor_stats(99, hp=100)
        with self.assertRaisesRegex(MvMzError, "Map not found"):
            self.adapter.teleport(999, 1, 1)


class TestBuildMvMzJctBundle(unittest.TestCase):
    def test_bundle_structure_checksum_and_portability(self) -> None:
        bundle = build_mvmz_jct_bundle(
            app_name="my_rpg_mz",
            author="zanex-dev",
            notes="RPG Maker MV/MZ 实时 CDP 预设",
        )
        self.assertEqual(bundle["format_version"], JCT_FORMAT_VERSION)
        self.assertEqual(bundle["meta"]["app_name"], "my_rpg_mz")
        self.assertEqual(bundle["meta"]["author"], "zanex-dev")
        self.assertEqual(bundle["table"]["app_name"], "my_rpg_mz")
        self.assertEqual(bundle["table"]["languages"], ["javascript"])

        # 独立复算 SHA-256 checksum
        body = {k: v for k, v in bundle.items() if k != "checksum"}
        canonical = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        expected_checksum = hashlib.sha256(canonical).hexdigest()
        self.assertEqual(bundle["checksum"], expected_checksum)

        # 校验必须覆盖的常用地址条目
        addrs = {entry["address"] for entry in bundle["table"]["addresses"]}
        for required_addr in (
            "$gameParty._gold",
            "$gamePlayer._moveSpeed",
            "$gamePlayer._through",
            "$gameSystem._encounterEnabled",
            "$gameSwitches._data",
            "$gameVariables._data",
            "$gameActors._data[1]._hp",
            "$gameActors._data[1]._mp",
            "$gameActors._data[1]._level",
        ):
            self.assertIn(required_addr, addrs)

        # 校验结构指纹完整覆盖全部地址与命令
        self.assertEqual(set(bundle["fingerprints"]["addresses"].keys()), addrs)
        cmds = {entry["call_path"] for entry in bundle["table"]["commands"]}
        self.assertEqual(set(bundle["fingerprints"]["commands"].keys()), cmds)

        # 校验便携性：绝不含本机绝对路径
        dumped = json.dumps(bundle, ensure_ascii=False)
        self.assertNotRegex(dumped, r"[A-Za-z]:[/\\]")
        self.assertNotIn("/Users/", dumped)
        self.assertNotIn("/home/", dumped)

    def test_bundle_invalid_metadata_rejected(self) -> None:
        with self.assertRaises(MvMzError):
            build_mvmz_jct_bundle(app_name="")
        with self.assertRaises(MvMzError):
            build_mvmz_jct_bundle(app_name="../escape")
        with self.assertRaises(MvMzError):
            build_mvmz_jct_bundle(author="bad\x00author")
        with self.assertRaises(MvMzError):
            build_mvmz_jct_bundle(notes=123)  # type: ignore[arg-type]

    @unittest.skipUnless(HAS_JIZAIHOU, "jizaihou package is not importable in this environment")
    def test_bundle_passes_real_jizaihou_loader_and_rebind(self) -> None:
        bundle_dict = build_mvmz_jct_bundle(
            app_name="rpgmaker_mvmz",
            author="zanex-dev",
            notes="smoke verify with real jizaihou loader",
        )
        loaded = load_jct_bundle(bundle_dict, verify_checksum=True)
        self.assertEqual(loaded.format_version, "1.0")
        self.assertEqual(loaded.table.app_name, "rpgmaker_mvmz")
        self.assertGreaterEqual(len(loaded.table.addresses), 10)
        self.assertGreaterEqual(len(loaded.table.commands), 5)

        # 篡改后必须触发 checksum 失败
        tampered = json.loads(json.dumps(bundle_dict))
        tampered["meta"]["notes"] = "tampered"
        with self.assertRaises(ValueError):
            load_jct_bundle(tampered, verify_checksum=True)

        # 真实 rebind 校验（应全部精确匹配，0 未解析）
        rebound_table, report = rebind_bundle_to_table(loaded, loaded.table)
        self.assertEqual(report.unresolved_count, 0)
        self.assertEqual(
            report.exact_count,
            len(loaded.table.addresses) + len(loaded.table.commands),
        )
        self.assertEqual(len(rebound_table.addresses), len(loaded.table.addresses))

        # 使用 jizaihou 原生 export_jct_bundle 导出后也能再次加载校验
        reexported = export_jct_bundle(loaded.table, author="zanex-dev", notes="roundtrip")
        reloaded = load_jct_bundle(reexported, verify_checksum=True)
        self.assertEqual(len(reloaded.table.addresses), len(loaded.table.addresses))


if __name__ == "__main__":
    unittest.main()
