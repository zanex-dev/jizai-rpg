"""RPG Maker MV / MZ 实时 CDP 语义适配器与便携 ``.jct.json`` 预设导出。

纯 Python ``>=3.15`` 标准库、零第三方依赖、零 DLL 注入，通过任意
``eval_fn(js_expr: str) -> Any`` 回调（可无缝对接 ``jizaihou`` 的
``PersistentCdpSession.evaluate_json`` / ``CdpVirtualStateSlot`` /
``engine.cdp_client``）读写运行中的 RPG Maker MV / MZ 游戏状态。

安全约束：
- 所有写入参数均做严格类型、边界与枚举校验（拒绝 ``bool`` 冒充 ``int``）；
- 所有传入 JS 的字符串与数值均仅通过校验后整数字面量、布尔字面量或
  ``json.dumps(..., ensure_ascii=True)`` 序列化，杜绝任意 JS 注入；
- 生成的 JS 表达式采用纯 ES5 IIFE（兼容旧版 MV NW.js/Chromium 与现代 MZ）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import hashlib
import json
import math
import re
from typing import Any

__all__ = [
    "JCT_FORMAT_VERSION",
    "GOLD_MIN",
    "GOLD_MAX",
    "MOVE_SPEED_MIN",
    "MOVE_SPEED_MAX",
    "VALID_CATALOG_KINDS",
    "MvMzError",
    "MvMzCdpAdapter",
    "build_mvmz_jct_bundle",
]

JCT_FORMAT_VERSION = "1.0"
GOLD_MIN = 0
GOLD_MAX = 999_999_999
MOVE_SPEED_MIN = 1
MOVE_SPEED_MAX = 6
ID_MIN = 1
ID_MAX = 999_999
ITEM_COUNT_MIN = 0
ITEM_COUNT_MAX = 999_999
STAT_MIN = 0
STAT_MAX = 999_999_999
LEVEL_MIN = 1
LEVEL_MAX = 999
VAR_INT_MIN = -2_147_483_648
VAR_INT_MAX = 2_147_483_647
COORD_MIN = 0
COORD_MAX = 9_999
CATALOG_LIMIT_MAX = 5_000
QUERY_LIMIT_MAX = 1_000
BATCH_ITEM_LIMIT = 500

VALID_CATALOG_KINDS: frozenset[str] = frozenset({"items", "weapons", "armors"})

_CATALOG_GLOBALS: dict[str, str] = {
    "items": "$dataItems",
    "weapons": "$dataWeapons",
    "armors": "$dataArmors",
}
_INVENTORY_FIELDS: dict[str, str] = {
    "items": "_items",
    "weapons": "_weapons",
    "armors": "_armors",
}

_ALLOWED_MUTATION_KEYS: frozenset[str] = frozenset(
    {
        "gold",
        "move_speed",
        "through",
        "encounter_disabled",
        "save_enabled",
        "menu_enabled",
        "recover_all",
        "teleport",
        "switches",
        "variables",
        "actors",
        "inventory",
    }
)
_ALLOWED_TELEPORT_KEYS: frozenset[str] = frozenset({"map_id", "x", "y"})
_ALLOWED_ACTOR_KEYS: frozenset[str] = frozenset({"actor_id", "hp", "mp", "level"})
_ALLOWED_INVENTORY_KEYS: frozenset[str] = frozenset({"kind", "item_id", "count"})

_POSITIVE_INT_KEY_RE = re.compile(r"^[1-9][0-9]{0,5}$")
_SAFE_APP_NAME_RE = re.compile(r"^[\w-][\w .-]{0,127}$")
_PATH_SPLIT_RE = re.compile(r"(?:\.|::|[:/])+")


class MvMzError(ValueError):
    """RPG Maker MV / MZ CDP 适配器的参数校验或运行时错误。"""


def _require_int(
    value: Any,
    name: str,
    *,
    min_value: int,
    max_value: int,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise MvMzError(f"{name} must be an integer, got {type(value).__name__}")
    if value < min_value or value > max_value:
        raise MvMzError(
            f"{name} out of range [{min_value}, {max_value}], got {value}"
        )
    return value


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise MvMzError(f"{name} must be a bool, got {type(value).__name__}")
    return value


def _require_str(value: Any, name: str, *, max_length: int = 256) -> str:
    if not isinstance(value, str):
        raise MvMzError(f"{name} must be a string, got {type(value).__name__}")
    if "\x00" in value:
        raise MvMzError(f"{name} must not contain NUL bytes")
    if len(value) > max_length:
        raise MvMzError(f"{name} exceeds maximum length {max_length}")
    return value


def _require_catalog_kind(kind: Any) -> str:
    if not isinstance(kind, str) or kind not in VALID_CATALOG_KINDS:
        allowed = ", ".join(sorted(VALID_CATALOG_KINDS))
        raise MvMzError(f"kind must be one of ({allowed}), got {kind!r}")
    return kind


def _parse_positive_id_key(raw_key: Any, label: str) -> int:
    """解析开关/变量字典键，仅接受正整数或纯正整数字符串（兼容 JSON 键）。"""
    if isinstance(raw_key, bool):
        raise MvMzError(f"{label} key must be a positive integer, got bool")
    if isinstance(raw_key, int):
        return _require_int(raw_key, label, min_value=ID_MIN, max_value=ID_MAX)
    if isinstance(raw_key, str):
        if not _POSITIVE_INT_KEY_RE.fullmatch(raw_key):
            raise MvMzError(f"{label} key must be a positive integer, got {raw_key!r}")
        return _require_int(int(raw_key), label, min_value=ID_MIN, max_value=ID_MAX)
    raise MvMzError(f"{label} key must be int or numeric str, got {type(raw_key).__name__}")


def _js_str(value: str) -> str:
    """将已校验字符串编码为纯 ASCII 安全 JS 字符串字面量（防引号与行分隔符逃逸）。"""
    return json.dumps(value, ensure_ascii=True)


def _js_bool(value: bool) -> str:
    return "true" if value else "false"


def _js_int(value: int) -> str:
    return f"{value:d}"


def _sanitize_var_scalar(value: Any) -> Any:
    """Python 侧兜底清洗变量值，避免非有限浮点数污染 JSON 响应。"""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


_JS_SAFE_VAR_VALUE_FN = (
    "function safeVarVal(v){"
    "if(v===undefined||v===null){return null;}"
    "var t=typeof v;"
    "if(t==='number'){return isFinite(v)?v:String(v);}"
    "if(t==='string'||t==='boolean'){return v;}"
    "if(t==='bigint'){return String(v);}"
    "if(t==='function'){return '[Function]';}"
    "if(t==='symbol'){return String(v);}"
    "try{"
    "var s=JSON.stringify(v);"
    "if(typeof s==='string'){return s.length>120?(s.slice(0,120)+'...'):s;}"
    "}catch(_e){}"
    "try{"
    "var tag=(v&&v.constructor&&v.constructor.name)?String(v.constructor.name):'Object';"
    "return '['+tag+']';"
    "}catch(_e2){return '[Object]';}"
    "}"
)

_JS_IN_GAME_GUARD = (
    "var _sc=(typeof SceneManager!=='undefined'&&SceneManager&&SceneManager._scene"
    "&&SceneManager._scene.constructor&&SceneManager._scene.constructor.name)"
    "?String(SceneManager._scene.constructor.name):'';"
    "if(_sc==='Scene_Boot'||_sc==='Scene_Title'){"
    "return {ok:false,error:'Game is not in active gameplay (current scene: '+_sc+'); please load a save or start a game first'};"
    "}"
    "if(typeof $gameMap!=='undefined'&&$gameMap){"
    "var _mid=Number((typeof $gameMap.mapId==='function'?$gameMap.mapId():$gameMap._mapId)||0);"
    "if(_mid<=0){"
    "return {ok:false,error:'Game is not in active gameplay (mapId is 0); please load a save or start a game first'};"
    "}"
    "}"
)


class MvMzCdpAdapter:
    """RPG Maker MV / MZ 实时 CDP 语义适配器。

    接收任意 ``eval_fn(js_expr: str) -> Any`` 回调（例如
    ``PersistentCdpSession.evaluate_json``），封装全部只读查询与受控写入操作。
    """

    def __init__(self, eval_fn: Callable[[str], Any]) -> None:
        if not callable(eval_fn):
            raise MvMzError("eval_fn must be callable")
        self._eval_fn = eval_fn

    def _eval(self, js_expr: str) -> Any:
        try:
            raw = self._eval_fn(js_expr)
        except MvMzError:
            raise
        except Exception as exc:
            raise MvMzError(f"CDP evaluation failed: {exc}") from exc

        if raw is None:
            raise MvMzError("CDP evaluation returned null/undefined")
        if isinstance(raw, Mapping) and "ok" in raw:
            ok_flag = raw.get("ok")
            if ok_flag is False:
                err_msg = str(raw.get("error") or "RPG Maker runtime error")
                raise MvMzError(err_msg)
            if ok_flag is True and "data" in raw:
                return raw["data"]
        return raw

    def _eval_dict(self, js_expr: str) -> dict[str, Any]:
        result = self._eval(js_expr)
        if not isinstance(result, Mapping):
            raise MvMzError(f"Expected object from CDP eval, got {type(result).__name__}")
        return dict(result)

    def _eval_list(self, js_expr: str) -> list[dict[str, Any]]:
        result = self._eval(js_expr)
        if not isinstance(result, list):
            raise MvMzError(f"Expected list from CDP eval, got {type(result).__name__}")
        return result

    # ------------------------------------------------------------------
    # 只读查询方法
    # ------------------------------------------------------------------

    def detect_engine(self) -> dict[str, Any]:
        """检测 RPG Maker MV / MZ 引擎类型、版本与当前是否在局内游戏中。"""
        expr = (
            "(function(){"
            "try{"
            "var hasUtils=(typeof Utils!=='undefined'&&Utils!==null);"
            "var rmName=hasUtils&&Utils.RPGMAKER_NAME?String(Utils.RPGMAKER_NAME):'';"
            "var rmVer=hasUtils&&Utils.RPGMAKER_VERSION?String(Utils.RPGMAKER_VERSION):'';"
            "var hasSys=(typeof $dataSystem!=='undefined'&&$dataSystem!==null);"
            "var title=hasSys&&$dataSystem.gameTitle?String($dataSystem.gameTitle):'';"
            "var hasParty=(typeof $gameParty!=='undefined'&&$gameParty!==null);"
            "var hasPlayer=(typeof $gamePlayer!=='undefined'&&$gamePlayer!==null);"
            "var hasMap=(typeof $gameMap!=='undefined'&&$gameMap!==null);"
            "var hasObjs=Boolean(hasParty&&hasPlayer&&hasMap);"
            "var sceneName='';"
            "if(typeof SceneManager!=='undefined'&&SceneManager&&SceneManager._scene&&SceneManager._scene.constructor){"
            "sceneName=String(SceneManager._scene.constructor.name||'');"
            "}"
            "var mapId=0;"
            "if(hasMap){"
            "mapId=Number((typeof $gameMap.mapId==='function'?$gameMap.mapId():$gameMap._mapId)||0);"
            "}"
            "var onTitle=(sceneName==='Scene_Boot'||sceneName==='Scene_Title');"
            "var inGame=Boolean(hasObjs&&!onTitle&&mapId>0);"
            "var detected=Boolean(rmName==='MV'||rmName==='MZ'||hasSys);"
            "var engine=rmName||(hasSys?'MV/MZ':'UNKNOWN');"
            "return {ok:true,data:{"
            "detected:detected,"
            "engine:engine,"
            "rpgmaker_name:rmName,"
            "rpgmaker_version:rmVer,"
            "has_data_system:hasSys,"
            "has_game_objects:hasObjs,"
            "in_game:inGame,"
            "scene:sceneName,"
            "game_title:title"
            "}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "detected": bool(data.get("detected", False)),
            "engine": str(data.get("engine", "UNKNOWN")),
            "rpgmaker_name": str(data.get("rpgmaker_name", "")),
            "rpgmaker_version": str(data.get("rpgmaker_version", "")),
            "has_data_system": bool(data.get("has_data_system", False)),
            "has_game_objects": bool(data.get("has_game_objects", False)),
            "in_game": bool(data.get("in_game", False)),
            "scene": str(data.get("scene", "")),
            "game_title": str(data.get("game_title", "")),
        }

    def get_overview(self) -> dict[str, Any]:
        """获取当前游戏总览：引擎、标题、金币、地图、玩家状态与系统开关。"""
        expr = (
            "(function(){"
            "try{"
            "if(typeof $gameParty==='undefined'||!$gameParty||"
            "typeof $gamePlayer==='undefined'||!$gamePlayer||"
            "typeof $gameMap==='undefined'||!$gameMap||"
            "typeof $gameSystem==='undefined'||!$gameSystem){"
            "return {ok:false,error:'RPG Maker game objects are not initialized'};"
            "}"
            "var hasUtils=(typeof Utils!=='undefined'&&Utils!==null);"
            "var rmName=hasUtils&&Utils.RPGMAKER_NAME?String(Utils.RPGMAKER_NAME):'';"
            "var rmVer=hasUtils&&Utils.RPGMAKER_VERSION?String(Utils.RPGMAKER_VERSION):'';"
            "var hasSys=(typeof $dataSystem!=='undefined'&&$dataSystem!==null);"
            "var engine=rmName||(hasSys?'MV/MZ':'UNKNOWN');"
            "var title=hasSys&&$dataSystem.gameTitle?String($dataSystem.gameTitle):'';"
            "var gold=Number((typeof $gameParty.gold==='function'?$gameParty.gold():$gameParty._gold)||0);"
            "var mapId=Number((typeof $gameMap.mapId==='function'?$gameMap.mapId():$gameMap._mapId)||0);"
            "var mapName='';"
            "if(typeof $dataMapInfos!=='undefined'&&Array.isArray($dataMapInfos)&&$dataMapInfos[mapId]&&$dataMapInfos[mapId].name){"
            "mapName=String($dataMapInfos[mapId].name);"
            "}else if(typeof $gameMap.displayName==='function'){"
            "mapName=String($gameMap.displayName()||'');"
            "}"
            "var px=Number((typeof $gamePlayer.x==='number'?$gamePlayer.x:$gamePlayer._x)||0);"
            "var py=Number((typeof $gamePlayer.y==='number'?$gamePlayer.y:$gamePlayer._y)||0);"
            "var speed=Number((typeof $gamePlayer.moveSpeed==='function'?$gamePlayer.moveSpeed():$gamePlayer._moveSpeed)||4);"
            "var through=Boolean(typeof $gamePlayer.isThrough==='function'?$gamePlayer.isThrough():$gamePlayer._through);"
            "var encEnabled=Boolean(typeof $gameSystem.isEncounterEnabled==='function'?$gameSystem.isEncounterEnabled():($gameSystem._encounterEnabled!==false));"
            "var saveEnabled=Boolean(typeof $gameSystem.isSaveEnabled==='function'?$gameSystem.isSaveEnabled():($gameSystem._saveEnabled!==false));"
            "var menuEnabled=Boolean(typeof $gameSystem.isMenuEnabled==='function'?$gameSystem.isMenuEnabled():($gameSystem._menuEnabled!==false));"
            "return {ok:true,data:{"
            "engine:engine,"
            "engine_version:rmVer,"
            "title:title,"
            "gold:gold,"
            "map_id:mapId,"
            "map_name:mapName,"
            "player:{x:px,y:py,move_speed:speed,through:through},"
            "system:{encounter_disabled:!encEnabled,save_enabled:saveEnabled,menu_enabled:menuEnabled}"
            "}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        player = data.get("player") if isinstance(data.get("player"), Mapping) else {}
        system = data.get("system") if isinstance(data.get("system"), Mapping) else {}
        return {
            "engine": str(data.get("engine", "UNKNOWN")),
            "engine_version": str(data.get("engine_version", "")),
            "title": str(data.get("title", "")),
            "gold": int(data.get("gold", 0)),
            "map_id": int(data.get("map_id", 0)),
            "map_name": str(data.get("map_name", "")),
            "player": {
                "x": int(player.get("x", 0)),
                "y": int(player.get("y", 0)),
                "move_speed": int(player.get("move_speed", 4)),
                "through": bool(player.get("through", False)),
            },
            "system": {
                "encounter_disabled": bool(system.get("encounter_disabled", False)),
                "save_enabled": bool(system.get("save_enabled", True)),
                "menu_enabled": bool(system.get("menu_enabled", True)),
            },
        }

    def list_maps(self) -> list[dict[str, Any]]:
        """读取 ``$dataMapInfos`` 返回有效地图列表。"""
        expr = (
            "(function(){"
            "try{"
            "if(typeof $dataMapInfos==='undefined'||!Array.isArray($dataMapInfos)){"
            "return {ok:false,error:'$dataMapInfos is not available'};"
            "}"
            "var out=[];"
            "for(var i=1;i<$dataMapInfos.length;i++){"
            "var m=$dataMapInfos[i];"
            "if(!m||typeof m!=='object'){continue;}"
            "out.push({id:Number(m.id||i),name:String(m.name||''),parent_id:Number(m.parentId||0),order:Number(m.order||0)});"
            "}"
            "return {ok:true,data:out};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        items = self._eval_list(expr)
        return [
            {
                "id": int(m.get("id", 0)),
                "name": str(m.get("name", "")),
                "parent_id": int(m.get("parent_id", 0)),
                "order": int(m.get("order", 0)),
            }
            for m in items
            if isinstance(m, Mapping)
        ]

    def list_catalog(
        self,
        kind: str,
        *,
        query: str = "",
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """读取指定类型的数据库图鉴（``items`` / ``weapons`` / ``armors``）。"""
        safe_kind = _require_catalog_kind(kind)
        safe_query = _require_str(query, "query", max_length=256).strip()
        safe_limit = _require_int(limit, "limit", min_value=1, max_value=CATALOG_LIMIT_MAX)
        global_name = _CATALOG_GLOBALS[safe_kind]

        expr = (
            "(function(){"
            "try{"
            f"if(typeof {global_name}==='undefined'||!Array.isArray({global_name}))"
            f"{{return {{ok:false,error:'{global_name} is not available'}};}}"
            f"var arr={global_name};"
            f"var q={_js_str(safe_query.lower())};"
            f"var lim={_js_int(safe_limit)};"
            f"var k={_js_str(safe_kind)};"
            "var out=[];"
            "for(var i=1;i<arr.length&&out.length<lim;i++){"
            "var it=arr[i];"
            "if(!it||typeof it!=='object'){continue;}"
            "var id=Number(it.id||i);"
            "var name=String(it.name||'');"
            "var desc=String(it.description||'');"
            "if(!name&&!desc){continue;}"
            "if(q){"
            "var hay=(name+' '+desc+' '+String(id)).toLowerCase();"
            "if(hay.indexOf(q)===-1){continue;}"
            "}"
            "out.push({id:id,kind:k,name:name,description:desc,price:Number(it.price||0),icon_index:Number(it.iconIndex||0)});"
            "}"
            "return {ok:true,data:out};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        items = self._eval_list(expr)
        return [
            {
                "id": int(it.get("id", 0)),
                "kind": safe_kind,
                "name": str(it.get("name", "")),
                "description": str(it.get("description", "")),
                "price": int(it.get("price", 0)),
                "icon_index": int(it.get("icon_index", 0)),
            }
            for it in items
            if isinstance(it, Mapping)
        ]

    def list_inventory(self) -> dict[str, list[dict[str, Any]]]:
        """读取 ``$gameParty`` 的道具/武器/防具背包并关联数据库名称。"""
        expr = (
            "(function(){"
            "try{"
            "if(typeof $gameParty==='undefined'||!$gameParty){"
            "return {ok:false,error:'$gameParty is not available'};"
            "}"
            "function collect(container,db){"
            "var out=[];"
            "if(!container||typeof container!=='object'){return out;}"
            "var keys=Object.keys(container);"
            "for(var i=0;i<keys.length;i++){"
            "var id=parseInt(keys[i],10);"
            "var count=Number(container[keys[i]]||0);"
            "if(!(id>0)||!(count>0)){continue;}"
            "var meta=(Array.isArray(db)&&db[id])?db[id]:null;"
            "out.push({"
            "id:id,"
            "name:meta&&meta.name?String(meta.name):'',"
            "count:count,"
            "description:meta&&meta.description?String(meta.description):'',"
            "price:meta&&meta.price?Number(meta.price):0,"
            "icon_index:meta&&meta.iconIndex?Number(meta.iconIndex):0"
            "});"
            "}"
            "out.sort(function(a,b){return a.id-b.id;});"
            "return out;"
            "}"
            "var dItems=(typeof $dataItems!=='undefined')?$dataItems:null;"
            "var dWeapons=(typeof $dataWeapons!=='undefined')?$dataWeapons:null;"
            "var dArmors=(typeof $dataArmors!=='undefined')?$dataArmors:null;"
            "return {ok:true,data:{"
            "items:collect($gameParty._items,dItems),"
            "weapons:collect($gameParty._weapons,dWeapons),"
            "armors:collect($gameParty._armors,dArmors)"
            "}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        result: dict[str, list[dict[str, Any]]] = {}
        for section in ("items", "weapons", "armors"):
            raw_list = data.get(section, [])
            if not isinstance(raw_list, list):
                raw_list = []
            result[section] = [
                {
                    "id": int(entry.get("id", 0)),
                    "name": str(entry.get("name", "")),
                    "count": int(entry.get("count", 0)),
                    "description": str(entry.get("description", "")),
                    "price": int(entry.get("price", 0)),
                    "icon_index": int(entry.get("icon_index", 0)),
                }
                for entry in raw_list
                if isinstance(entry, Mapping)
            ]
        return result

    def list_actors(self) -> list[dict[str, Any]]:
        """读取 ``$gameActors`` 与 ``$gameParty.members()`` 中的角色关键属性。"""
        expr = (
            "(function(){"
            "try{"
            "var hasActors=(typeof $gameActors!=='undefined'&&$gameActors!==null);"
            "var hasParty=(typeof $gameParty!=='undefined'&&$gameParty!==null);"
            "if(!hasActors&&!hasParty){"
            "return {ok:false,error:'$gameActors and $gameParty are not available'};"
            "}"
            "var partySet={};"
            "var seen={};"
            "var list=[];"
            "function readExp(a){"
            "if(typeof a.currentExp==='function'){return Number(a.currentExp()||0);}"
            "if(typeof a._exp==='number'){return Number(a._exp||0);}"
            "if(a._exp&&typeof a._exp==='object'){return Number(a._exp[a._classId]||0);}"
            "return 0;"
            "}"
            "function pack(a,inParty){"
            "var aid=Number((typeof a.actorId==='function'?a.actorId():a._actorId)||0);"
            "if(!(aid>0)||seen[aid]){return;}"
            "seen[aid]=true;"
            "list.push({"
            "actor_id:aid,"
            "name:String((typeof a.name==='function'?a.name():a._name)||''),"
            "nickname:String((typeof a.nickname==='function'?a.nickname():a._nickname)||''),"
            "level:Number((typeof a.level==='number'?a.level:a._level)||1),"
            "hp:Number((typeof a.hp==='number'?a.hp:a._hp)||0),"
            "mhp:Number((typeof a.mhp==='number'?a.mhp:(typeof a.param==='function'?a.param(0):a._mhp))||0),"
            "mp:Number((typeof a.mp==='number'?a.mp:a._mp)||0),"
            "mmp:Number((typeof a.mmp==='number'?a.mmp:(typeof a.param==='function'?a.param(1):a._mmp))||0),"
            "tp:Number((typeof a.tp==='number'?a.tp:a._tp)||0),"
            "exp:readExp(a),"
            "in_party:Boolean(inParty)"
            "});"
            "}"
            "var members=[];"
            "if(hasParty){"
            "if(typeof $gameParty.allMembers==='function'){members=$gameParty.allMembers()||[];}"
            "else if(typeof $gameParty.members==='function'){members=$gameParty.members()||[];}"
            "}"
            "for(var i=0;i<members.length;i++){"
            "var m=members[i];"
            "if(!m){continue;}"
            "var mid=Number((typeof m.actorId==='function'?m.actorId():m._actorId)||0);"
            "if(mid>0){partySet[mid]=true;pack(m,true);}"
            "}"
            "if(hasActors&&Array.isArray($gameActors._data)){"
            "for(var j=1;j<$gameActors._data.length;j++){"
            "var a=$gameActors._data[j];"
            "if(!a){continue;}"
            "var aid=Number((typeof a.actorId==='function'?a.actorId():a._actorId)||j);"
            "pack(a,Boolean(partySet[aid]));"
            "}"
            "}"
            "list.sort(function(x,y){return x.actor_id-y.actor_id;});"
            "return {ok:true,data:list};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        items = self._eval_list(expr)
        return [
            {
                "actor_id": int(a.get("actor_id", 0)),
                "name": str(a.get("name", "")),
                "nickname": str(a.get("nickname", "")),
                "level": int(a.get("level", 1)),
                "hp": int(a.get("hp", 0)),
                "mhp": int(a.get("mhp", 0)),
                "mp": int(a.get("mp", 0)),
                "mmp": int(a.get("mmp", 0)),
                "tp": int(a.get("tp", 0)),
                "exp": int(a.get("exp", 0)),
                "in_party": bool(a.get("in_party", False)),
            }
            for a in items
            if isinstance(a, Mapping)
        ]

    def query_switches(
        self,
        *,
        query: str = "",
        only_on: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """分页检索全局开关（``$gameSwitches`` + ``$dataSystem.switches``）。"""
        safe_query = _require_str(query, "query", max_length=256).strip()
        safe_only_on = _require_bool(only_on, "only_on")
        safe_offset = _require_int(offset, "offset", min_value=0, max_value=ID_MAX)
        safe_limit = _require_int(limit, "limit", min_value=1, max_value=QUERY_LIMIT_MAX)

        expr = (
            "(function(){"
            "try{"
            "if(typeof $gameSwitches==='undefined'||!$gameSwitches){"
            "return {ok:false,error:'$gameSwitches is not available'};"
            "}"
            "var names=(typeof $dataSystem!=='undefined'&&$dataSystem&&Array.isArray($dataSystem.switches))?$dataSystem.switches:[];"
            "var raw=Array.isArray($gameSwitches._data)?$gameSwitches._data:[];"
            "var maxId=Math.max(names.length-1,raw.length-1,0);"
            f"var q={_js_str(safe_query.lower())};"
            f"var onlyOn={_js_bool(safe_only_on)};"
            f"var off={_js_int(safe_offset)};"
            f"var lim={_js_int(safe_limit)};"
            "var total=0;"
            "var items=[];"
            "for(var i=1;i<=maxId;i++){"
            "var name=names[i]?String(names[i]):'';"
            "var val=Boolean(typeof $gameSwitches.value==='function'?$gameSwitches.value(i):raw[i]);"
            "if(onlyOn&&!val){continue;}"
            "if(q){"
            "var hay=(name+' '+String(i)).toLowerCase();"
            "if(hay.indexOf(q)===-1){continue;}"
            "}"
            "if(total>=off&&items.length<lim){"
            "items.push({id:i,name:name,value:val});"
            "}"
            "total++;"
            "}"
            "return {ok:true,data:{total:total,offset:off,limit:lim,max_id:maxId,items:items}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        raw_items = data.get("items", [])
        if not isinstance(raw_items, list):
            raw_items = []
        return {
            "total": int(data.get("total", 0)),
            "offset": safe_offset,
            "limit": safe_limit,
            "max_id": int(data.get("max_id", 0)),
            "items": [
                {
                    "id": int(it.get("id", 0)),
                    "name": str(it.get("name", "")),
                    "value": bool(it.get("value", False)),
                }
                for it in raw_items
                if isinstance(it, Mapping)
            ],
        }

    def query_variables(
        self,
        *,
        query: str = "",
        non_zero: bool = False,
        offset: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        """分页检索全局变量（``$gameVariables`` + ``$dataSystem.variables``）。"""
        safe_query = _require_str(query, "query", max_length=256).strip()
        safe_non_zero = _require_bool(non_zero, "non_zero")
        safe_offset = _require_int(offset, "offset", min_value=0, max_value=ID_MAX)
        safe_limit = _require_int(limit, "limit", min_value=1, max_value=QUERY_LIMIT_MAX)

        expr = (
            "(function(){"
            "try{"
            "if(typeof $gameVariables==='undefined'||!$gameVariables){"
            "return {ok:false,error:'$gameVariables is not available'};"
            "}"
            f"{_JS_SAFE_VAR_VALUE_FN}"
            "var names=(typeof $dataSystem!=='undefined'&&$dataSystem&&Array.isArray($dataSystem.variables))?$dataSystem.variables:[];"
            "var raw=Array.isArray($gameVariables._data)?$gameVariables._data:[];"
            "var maxId=Math.max(names.length-1,raw.length-1,0);"
            f"var q={_js_str(safe_query.lower())};"
            f"var nonZero={_js_bool(safe_non_zero)};"
            f"var off={_js_int(safe_offset)};"
            f"var lim={_js_int(safe_limit)};"
            "var total=0;"
            "var items=[];"
            "for(var i=1;i<=maxId;i++){"
            "var name=names[i]?String(names[i]):'';"
            "var rawVal=(typeof $gameVariables.value==='function')?$gameVariables.value(i):(raw[i]!==undefined?raw[i]:0);"
            "if(rawVal===undefined){rawVal=0;}"
            "var val=safeVarVal(rawVal);"
            "if(nonZero&&(val===0||val===''||val===null)){continue;}"
            "if(q){"
            "var hay=(name+' '+String(i)).toLowerCase();"
            "if(hay.indexOf(q)===-1){continue;}"
            "}"
            "if(total>=off&&items.length<lim){"
            "items.push({id:i,name:name,value:val});"
            "}"
            "total++;"
            "}"
            "return {ok:true,data:{total:total,offset:off,limit:lim,max_id:maxId,items:items}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        raw_items = data.get("items", [])
        if not isinstance(raw_items, list):
            raw_items = []
        return {
            "total": int(data.get("total", 0)),
            "offset": safe_offset,
            "limit": safe_limit,
            "max_id": int(data.get("max_id", 0)),
            "items": [
                {
                    "id": int(it.get("id", 0)),
                    "name": str(it.get("name", "")),
                    "value": _sanitize_var_scalar(it.get("value", 0)),
                }
                for it in raw_items
                if isinstance(it, Mapping)
            ],
        }

    # ------------------------------------------------------------------
    # 受控写入方法
    # ------------------------------------------------------------------

    def set_gold(self, amount: int) -> dict[str, Any]:
        """设置队伍持有金币（``0 <= amount <= 999_999_999``）。"""
        safe_amount = _require_int(amount, "amount", min_value=GOLD_MIN, max_value=GOLD_MAX)
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameParty==='undefined'||!$gameParty){"
            "return {ok:false,error:'$gameParty is not available'};"
            "}"
            f"var target={_js_int(safe_amount)};"
            "var before=Number((typeof $gameParty.gold==='function'?$gameParty.gold():$gameParty._gold)||0);"
            "if(typeof $gameParty.gainGold==='function'){$gameParty.gainGold(target-before);}"
            "var cur=Number((typeof $gameParty.gold==='function'?$gameParty.gold():$gameParty._gold)||0);"
            "if(cur!==target){$gameParty._gold=target;}"
            "var after=Number((typeof $gameParty.gold==='function'?$gameParty.gold():$gameParty._gold)||0);"
            "return {ok:true,data:{ok:true,field:'gold',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "gold",
            "before": int(data.get("before", 0)),
            "after": int(data.get("after", safe_amount)),
        }

    def set_item(self, kind: str, item_id: int, count: int) -> dict[str, Any]:
        """设置指定道具/武器/防具持有数量，计算差值后调用 ``$gameParty.gainItem``。"""
        safe_kind = _require_catalog_kind(kind)
        safe_item_id = _require_int(item_id, "item_id", min_value=ID_MIN, max_value=ID_MAX)
        safe_count = _require_int(count, "count", min_value=ITEM_COUNT_MIN, max_value=ITEM_COUNT_MAX)
        db_global = _CATALOG_GLOBALS[safe_kind]
        inv_field = _INVENTORY_FIELDS[safe_kind]

        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameParty==='undefined'||!$gameParty){"
            "return {ok:false,error:'$gameParty is not available'};"
            "}"
            f"if(typeof {db_global}==='undefined'||!Array.isArray({db_global}))"
            f"{{return {{ok:false,error:'{db_global} is not available'}};}}"
            f"var itemId={_js_int(safe_item_id)};"
            f"var target={_js_int(safe_count)};"
            f"var dataObj={db_global}[itemId];"
            "if(!dataObj||typeof dataObj!=='object'){"
            "return {ok:false,error:'Item not found in database: '+String(itemId)};"
            "}"
            "var before=Number((typeof $gameParty.numItems==='function'"
            "?$gameParty.numItems(dataObj)"
            f":($gameParty.{inv_field}?$gameParty.{inv_field}[itemId]:0))||0);"
            "var delta=target-before;"
            "if(delta!==0){"
            "if(typeof $gameParty.gainItem==='function'){$gameParty.gainItem(dataObj,delta);}"
            "else{"
            f"if(!$gameParty.{inv_field}){{$gameParty.{inv_field}={{}};}}"
            f"if(target>0){{$gameParty.{inv_field}[itemId]=target;}}"
            f"else{{delete $gameParty.{inv_field}[itemId];}}"
            "}"
            "}"
            "var after=Number((typeof $gameParty.numItems==='function'"
            "?$gameParty.numItems(dataObj)"
            f":($gameParty.{inv_field}?$gameParty.{inv_field}[itemId]:0))||0);"
            "var actualDelta=after-before;"
            "return {ok:true,data:{"
            f"ok:true,kind:{_js_str(safe_kind)},item_id:itemId,"
            "name:String(dataObj.name||''),before:before,after:after,requested:target,"
            "delta:actualDelta,clamped:(after!==target)"
            "}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        before_val = int(data.get("before", 0))
        after_val = int(data.get("after", 0))
        requested_val = int(data.get("requested", safe_count))
        actual_delta = after_val - before_val
        clamped_val = bool(data.get("clamped", after_val != requested_val))
        return {
            "ok": True,
            "kind": safe_kind,
            "item_id": safe_item_id,
            "name": str(data.get("name", "")),
            "before": before_val,
            "after": after_val,
            "requested": requested_val,
            "delta": actual_delta,
            "clamped": clamped_val,
        }

    def set_actor_stats(
        self,
        actor_id: int,
        *,
        hp: int | None = None,
        mp: int | None = None,
        level: int | None = None,
    ) -> dict[str, Any]:
        """受控修改指定角色的等级、HP 或 MP（先调等级再设 HP/MP）。"""
        safe_actor_id = _require_int(actor_id, "actor_id", min_value=ID_MIN, max_value=ID_MAX)
        if hp is None and mp is None and level is None:
            raise MvMzError("At least one of hp, mp, or level must be provided")

        safe_hp = (
            None
            if hp is None
            else _require_int(hp, "hp", min_value=STAT_MIN, max_value=STAT_MAX)
        )
        safe_mp = (
            None
            if mp is None
            else _require_int(mp, "mp", min_value=STAT_MIN, max_value=STAT_MAX)
        )
        safe_level = (
            None
            if level is None
            else _require_int(level, "level", min_value=LEVEL_MIN, max_value=LEVEL_MAX)
        )

        hp_js = "null" if safe_hp is None else _js_int(safe_hp)
        mp_js = "null" if safe_mp is None else _js_int(safe_mp)
        lvl_js = "null" if safe_level is None else _js_int(safe_level)

        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameActors==='undefined'||!$gameActors){"
            "return {ok:false,error:'$gameActors is not available'};"
            "}"
            f"var aid={_js_int(safe_actor_id)};"
            "var actor=(typeof $gameActors.actor==='function')?$gameActors.actor(aid):"
            "(Array.isArray($gameActors._data)?$gameActors._data[aid]:null);"
            "if(!actor||typeof actor!=='object'){"
            "return {ok:false,error:'Actor not found: '+String(aid)};"
            "}"
            "var before={"
            "hp:Number((typeof actor.hp==='number'?actor.hp:actor._hp)||0),"
            "mp:Number((typeof actor.mp==='number'?actor.mp:actor._mp)||0),"
            "level:Number((typeof actor.level==='number'?actor.level:actor._level)||1)"
            "};"
            f"var nextLevel={lvl_js};"
            f"var nextHp={hp_js};"
            f"var nextMp={mp_js};"
            "if(nextLevel!==null){"
            "if(typeof actor.changeLevel==='function'){actor.changeLevel(nextLevel,false);}"
            "else{actor._level=nextLevel;}"
            "}"
            "if(nextHp!==null){"
            "if(typeof actor.setHp==='function'){actor.setHp(nextHp);}"
            "else{actor._hp=nextHp;}"
            "}"
            "if(nextMp!==null){"
            "if(typeof actor.setMp==='function'){actor.setMp(nextMp);}"
            "else{actor._mp=nextMp;}"
            "}"
            "if(typeof actor.refresh==='function'){actor.refresh();}"
            "var after={"
            "hp:Number((typeof actor.hp==='number'?actor.hp:actor._hp)||0),"
            "mp:Number((typeof actor.mp==='number'?actor.mp:actor._mp)||0),"
            "level:Number((typeof actor.level==='number'?actor.level:actor._level)||1),"
            "mhp:Number((typeof actor.mhp==='number'?actor.mhp:(typeof actor.param==='function'?actor.param(0):actor._mhp))||0),"
            "mmp:Number((typeof actor.mmp==='number'?actor.mmp:(typeof actor.param==='function'?actor.param(1):actor._mmp))||0)"
            "};"
            "var name=String((typeof actor.name==='function'?actor.name():actor._name)||'');"
            "return {ok:true,data:{ok:true,actor_id:aid,name:name,before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        before = data.get("before") if isinstance(data.get("before"), Mapping) else {}
        after = data.get("after") if isinstance(data.get("after"), Mapping) else {}
        return {
            "ok": True,
            "actor_id": safe_actor_id,
            "name": str(data.get("name", "")),
            "before": {
                "hp": int(before.get("hp", 0)),
                "mp": int(before.get("mp", 0)),
                "level": int(before.get("level", 1)),
            },
            "after": {
                "hp": int(after.get("hp", 0)),
                "mp": int(after.get("mp", 0)),
                "level": int(after.get("level", 1)),
                "mhp": int(after.get("mhp", 0)),
                "mmp": int(after.get("mmp", 0)),
            },
        }

    def set_switch(self, switch_id: int, value: bool) -> dict[str, Any]:
        """设置指定全局开关状态。"""
        safe_id = _require_int(switch_id, "switch_id", min_value=ID_MIN, max_value=ID_MAX)
        safe_val = _require_bool(value, "value")
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameSwitches==='undefined'||!$gameSwitches){"
            "return {ok:false,error:'$gameSwitches is not available'};"
            "}"
            f"var sid={_js_int(safe_id)};"
            f"var nextVal={_js_bool(safe_val)};"
            "var before=Boolean(typeof $gameSwitches.value==='function'?$gameSwitches.value(sid):($gameSwitches._data&&$gameSwitches._data[sid]));"
            "if(typeof $gameSwitches.setValue==='function'){$gameSwitches.setValue(sid,nextVal);}"
            "else{if(!Array.isArray($gameSwitches._data)){$gameSwitches._data=[];}$gameSwitches._data[sid]=nextVal;}"
            "var after=Boolean(typeof $gameSwitches.value==='function'?$gameSwitches.value(sid):($gameSwitches._data&&$gameSwitches._data[sid]));"
            "var names=(typeof $dataSystem!=='undefined'&&$dataSystem&&Array.isArray($dataSystem.switches))?$dataSystem.switches:[];"
            "return {ok:true,data:{ok:true,switch_id:sid,name:names[sid]?String(names[sid]):'',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "switch_id": safe_id,
            "name": str(data.get("name", "")),
            "before": bool(data.get("before", False)),
            "after": bool(data.get("after", safe_val)),
        }

    def set_variable(self, var_id: int, value: int) -> dict[str, Any]:
        """设置指定全局整数变量的值。"""
        safe_id = _require_int(var_id, "var_id", min_value=ID_MIN, max_value=ID_MAX)
        safe_val = _require_int(value, "value", min_value=VAR_INT_MIN, max_value=VAR_INT_MAX)
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameVariables==='undefined'||!$gameVariables){"
            "return {ok:false,error:'$gameVariables is not available'};"
            "}"
            f"{_JS_SAFE_VAR_VALUE_FN}"
            f"var vid={_js_int(safe_id)};"
            f"var nextVal={_js_int(safe_val)};"
            "var beforeRaw=(typeof $gameVariables.value==='function')?$gameVariables.value(vid):(($gameVariables._data&&$gameVariables._data[vid])!==undefined?$gameVariables._data[vid]:0);"
            "if(beforeRaw===undefined){beforeRaw=0;}"
            "var before=safeVarVal(beforeRaw);"
            "if(typeof $gameVariables.setValue==='function'){$gameVariables.setValue(vid,nextVal);}"
            "else{if(!Array.isArray($gameVariables._data)){$gameVariables._data=[];}$gameVariables._data[vid]=nextVal;}"
            "var afterRaw=(typeof $gameVariables.value==='function')?$gameVariables.value(vid):(($gameVariables._data&&$gameVariables._data[vid])!==undefined?$gameVariables._data[vid]:0);"
            "if(afterRaw===undefined){afterRaw=0;}"
            "var after=safeVarVal(afterRaw);"
            "var names=(typeof $dataSystem!=='undefined'&&$dataSystem&&Array.isArray($dataSystem.variables))?$dataSystem.variables:[];"
            "return {ok:true,data:{ok:true,var_id:vid,name:names[vid]?String(names[vid]):'',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "var_id": safe_id,
            "name": str(data.get("name", "")),
            "before": _sanitize_var_scalar(data.get("before", 0)),
            "after": _sanitize_var_scalar(data.get("after", safe_val)),
        }

    def teleport(self, map_id: int, x: int, y: int) -> dict[str, Any]:
        """预约将玩家传送到目标地图与坐标（调用 ``$gamePlayer.reserveTransfer``）。"""
        safe_map_id = _require_int(map_id, "map_id", min_value=ID_MIN, max_value=ID_MAX)
        safe_x = _require_int(x, "x", min_value=COORD_MIN, max_value=COORD_MAX)
        safe_y = _require_int(y, "y", min_value=COORD_MIN, max_value=COORD_MAX)

        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gamePlayer==='undefined'||!$gamePlayer){"
            "return {ok:false,error:'$gamePlayer is not available'};"
            "}"
            f"var mid={_js_int(safe_map_id)};"
            f"var tx={_js_int(safe_x)};"
            f"var ty={_js_int(safe_y)};"
            "var mapName='';"
            "if(typeof $dataMapInfos!=='undefined'&&Array.isArray($dataMapInfos)&&$dataMapInfos.length>0){"
            "if(!$dataMapInfos[mid]){return {ok:false,error:'Map not found: '+String(mid)};}"
            "mapName=String($dataMapInfos[mid].name||'');"
            "}"
            "var prevMap=(typeof $gameMap!=='undefined'&&$gameMap)?Number((typeof $gameMap.mapId==='function'?$gameMap.mapId():$gameMap._mapId)||0):0;"
            "var prevX=Number((typeof $gamePlayer.x==='number'?$gamePlayer.x:$gamePlayer._x)||0);"
            "var prevY=Number((typeof $gamePlayer.y==='number'?$gamePlayer.y:$gamePlayer._y)||0);"
            "if(typeof $gamePlayer.reserveTransfer!=='function'){"
            "return {ok:false,error:'$gamePlayer.reserveTransfer is not available'};"
            "}"
            "$gamePlayer.reserveTransfer(mid,tx,ty,0,0);"
            "return {ok:true,data:{"
            "ok:true,"
            "before:{map_id:prevMap,x:prevX,y:prevY},"
            "target:{map_id:mid,x:tx,y:ty},"
            "map_name:mapName"
            "}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        before = data.get("before") if isinstance(data.get("before"), Mapping) else {}
        return {
            "ok": True,
            "before": {
                "map_id": int(before.get("map_id", 0)),
                "x": int(before.get("x", 0)),
                "y": int(before.get("y", 0)),
            },
            "target": {"map_id": safe_map_id, "x": safe_x, "y": safe_y},
            "map_name": str(data.get("map_name", "")),
        }

    def set_through(self, enabled: bool) -> dict[str, Any]:
        """切换主角穿墙状态（``$gamePlayer.setThrough``）。"""
        safe_enabled = _require_bool(enabled, "enabled")
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gamePlayer==='undefined'||!$gamePlayer){"
            "return {ok:false,error:'$gamePlayer is not available'};"
            "}"
            f"var nextVal={_js_bool(safe_enabled)};"
            "var before=Boolean(typeof $gamePlayer.isThrough==='function'?$gamePlayer.isThrough():$gamePlayer._through);"
            "if(typeof $gamePlayer.setThrough==='function'){$gamePlayer.setThrough(nextVal);}"
            "else{$gamePlayer._through=nextVal;}"
            "var after=Boolean(typeof $gamePlayer.isThrough==='function'?$gamePlayer.isThrough():$gamePlayer._through);"
            "return {ok:true,data:{ok:true,field:'through',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "through",
            "before": bool(data.get("before", False)),
            "after": bool(data.get("after", safe_enabled)),
        }

    def set_move_speed(self, speed: int) -> dict[str, Any]:
        """设置主角移动速度（``1 <= speed <= 6``）。"""
        safe_speed = _require_int(
            speed, "speed", min_value=MOVE_SPEED_MIN, max_value=MOVE_SPEED_MAX
        )
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gamePlayer==='undefined'||!$gamePlayer){"
            "return {ok:false,error:'$gamePlayer is not available'};"
            "}"
            f"var nextVal={_js_int(safe_speed)};"
            "var before=Number((typeof $gamePlayer.moveSpeed==='function'?$gamePlayer.moveSpeed():$gamePlayer._moveSpeed)||4);"
            "if(typeof $gamePlayer.setMoveSpeed==='function'){$gamePlayer.setMoveSpeed(nextVal);}"
            "else{$gamePlayer._moveSpeed=nextVal;}"
            "var after=Number((typeof $gamePlayer.moveSpeed==='function'?$gamePlayer.moveSpeed():$gamePlayer._moveSpeed)||4);"
            "return {ok:true,data:{ok:true,field:'move_speed',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "move_speed",
            "before": int(data.get("before", 4)),
            "after": int(data.get("after", safe_speed)),
        }

    def set_encounter_disabled(self, disabled: bool) -> dict[str, Any]:
        """切换全局无遇敌开关（``disabled=True`` 对应 ``$gameSystem.disableEncounter()``）。"""
        safe_disabled = _require_bool(disabled, "disabled")
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameSystem==='undefined'||!$gameSystem){"
            "return {ok:false,error:'$gameSystem is not available'};"
            "}"
            f"var disableFlag={_js_bool(safe_disabled)};"
            "var beforeEnabled=Boolean(typeof $gameSystem.isEncounterEnabled==='function'?$gameSystem.isEncounterEnabled():($gameSystem._encounterEnabled!==false));"
            "if(disableFlag){"
            "if(typeof $gameSystem.disableEncounter==='function'){$gameSystem.disableEncounter();}"
            "else{$gameSystem._encounterEnabled=false;}"
            "}else{"
            "if(typeof $gameSystem.enableEncounter==='function'){$gameSystem.enableEncounter();}"
            "else{$gameSystem._encounterEnabled=true;}"
            "}"
            "var afterEnabled=Boolean(typeof $gameSystem.isEncounterEnabled==='function'?$gameSystem.isEncounterEnabled():($gameSystem._encounterEnabled!==false));"
            "return {ok:true,data:{ok:true,field:'encounter_disabled',before:!beforeEnabled,after:!afterEnabled}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "encounter_disabled",
            "before": bool(data.get("before", False)),
            "after": bool(data.get("after", safe_disabled)),
        }

    def set_save_enabled(self, enabled: bool) -> dict[str, Any]:
        """切换是否允许存档（``$gameSystem.enableSave`` / ``disableSave``）。"""
        safe_enabled = _require_bool(enabled, "enabled")
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameSystem==='undefined'||!$gameSystem){"
            "return {ok:false,error:'$gameSystem is not available'};"
            "}"
            f"var nextVal={_js_bool(safe_enabled)};"
            "var before=Boolean(typeof $gameSystem.isSaveEnabled==='function'?$gameSystem.isSaveEnabled():($gameSystem._saveEnabled!==false));"
            "if(nextVal){"
            "if(typeof $gameSystem.enableSave==='function'){$gameSystem.enableSave();}"
            "else{$gameSystem._saveEnabled=true;}"
            "}else{"
            "if(typeof $gameSystem.disableSave==='function'){$gameSystem.disableSave();}"
            "else{$gameSystem._saveEnabled=false;}"
            "}"
            "var after=Boolean(typeof $gameSystem.isSaveEnabled==='function'?$gameSystem.isSaveEnabled():($gameSystem._saveEnabled!==false));"
            "return {ok:true,data:{ok:true,field:'save_enabled',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "save_enabled",
            "before": bool(data.get("before", True)),
            "after": bool(data.get("after", safe_enabled)),
        }

    def set_menu_enabled(self, enabled: bool) -> dict[str, Any]:
        """切换是否允许打开菜单（``$gameSystem.enableMenu`` / ``disableMenu``）。"""
        safe_enabled = _require_bool(enabled, "enabled")
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameSystem==='undefined'||!$gameSystem){"
            "return {ok:false,error:'$gameSystem is not available'};"
            "}"
            f"var nextVal={_js_bool(safe_enabled)};"
            "var before=Boolean(typeof $gameSystem.isMenuEnabled==='function'?$gameSystem.isMenuEnabled():($gameSystem._menuEnabled!==false));"
            "if(nextVal){"
            "if(typeof $gameSystem.enableMenu==='function'){$gameSystem.enableMenu();}"
            "else{$gameSystem._menuEnabled=true;}"
            "}else{"
            "if(typeof $gameSystem.disableMenu==='function'){$gameSystem.disableMenu();}"
            "else{$gameSystem._menuEnabled=false;}"
            "}"
            "var after=Boolean(typeof $gameSystem.isMenuEnabled==='function'?$gameSystem.isMenuEnabled():($gameSystem._menuEnabled!==false));"
            "return {ok:true,data:{ok:true,field:'menu_enabled',before:before,after:after}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        return {
            "ok": True,
            "field": "menu_enabled",
            "before": bool(data.get("before", True)),
            "after": bool(data.get("after", safe_enabled)),
        }

    def recover_all(self) -> dict[str, Any]:
        """将当前队伍全部成员恢复至满 HP/MP 并清除异常状态。"""
        expr = (
            "(function(){"
            "try{"
            f"{_JS_IN_GAME_GUARD}"
            "if(typeof $gameParty==='undefined'||!$gameParty){"
            "return {ok:false,error:'$gameParty is not available'};"
            "}"
            "var members=[];"
            "if(typeof $gameParty.allMembers==='function'){members=$gameParty.allMembers()||[];}"
            "else if(typeof $gameParty.members==='function'){members=$gameParty.members()||[];}"
            "var actors=[];"
            "for(var i=0;i<members.length;i++){"
            "var a=members[i];"
            "if(!a||typeof a!=='object'){continue;}"
            "if(typeof a.recoverAll==='function'){a.recoverAll();}"
            "else{"
            "if(typeof a.mhp==='number'){a._hp=a.mhp;}"
            "if(typeof a.mmp==='number'){a._mp=a.mmp;}"
            "}"
            "actors.push({"
            "actor_id:Number((typeof a.actorId==='function'?a.actorId():a._actorId)||0),"
            "name:String((typeof a.name==='function'?a.name():a._name)||''),"
            "hp:Number((typeof a.hp==='number'?a.hp:a._hp)||0),"
            "mhp:Number((typeof a.mhp==='number'?a.mhp:a._mhp)||0),"
            "mp:Number((typeof a.mp==='number'?a.mp:a._mp)||0),"
            "mmp:Number((typeof a.mmp==='number'?a.mmp:a._mmp)||0)"
            "});"
            "}"
            "return {ok:true,data:{ok:true,recovered_count:actors.length,actors:actors}};"
            "}catch(e){return {ok:false,error:String(e&&e.message?e.message:e)};}"
            "})()"
        )
        data = self._eval_dict(expr)
        raw_actors = data.get("actors", [])
        if not isinstance(raw_actors, list):
            raw_actors = []
        actors = [
            {
                "actor_id": int(a.get("actor_id", 0)),
                "name": str(a.get("name", "")),
                "hp": int(a.get("hp", 0)),
                "mhp": int(a.get("mhp", 0)),
                "mp": int(a.get("mp", 0)),
                "mmp": int(a.get("mmp", 0)),
            }
            for a in raw_actors
            if isinstance(a, Mapping)
        ]
        return {
            "ok": True,
            "recovered_count": len(actors),
            "actors": actors,
        }

    def _preflight_targets(self, planned: list[dict[str, Any]]) -> None:
        targets = []
        for step in planned:
            op = step["op"]
            if op == "set_item":
                targets.append((step["kind"], step["item_id"]))
            elif op == "set_actor_stats":
                targets.append(("actors", step["actor_id"]))
            elif op == "teleport":
                targets.append(("maps", step["map_id"]))
            elif op == "set_switch":
                targets.append(("switches", step["switch_id"]))
            elif op == "set_variable":
                targets.append(("variables", step["var_id"]))
        if not targets:
            return

        # Only read database tables here. Calling $gameActors.actor can create an actor.
        self._eval_dict(
            "(function(){"
            f"var targets={json.dumps(targets, ensure_ascii=True)};"
            "var sys=typeof $dataSystem!=='undefined'&&$dataSystem||{};"
            "var db={items:typeof $dataItems!=='undefined'&&$dataItems,"
            "weapons:typeof $dataWeapons!=='undefined'&&$dataWeapons,"
            "armors:typeof $dataArmors!=='undefined'&&$dataArmors,"
            "actors:typeof $dataActors!=='undefined'&&$dataActors,"
            "maps:typeof $dataMapInfos!=='undefined'&&$dataMapInfos,"
            "switches:sys.switches,variables:sys.variables};"
            "for(var i=0;i<targets.length;i++){"
            "var kind=targets[i][0],id=targets[i][1],table=db[kind];"
            "var indexed=kind==='switches'||kind==='variables';"
            "if(!Array.isArray(table)||(indexed?id>=table.length:!table[id]||typeof table[id]!=='object')){"
            "return {ok:false,error:'Missing target: '+kind+' #'+id};"
            "}}return {ok:true,data:{}};})()"
        )

    def apply_mutations(
        self,
        operations: Mapping[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """统一批量变更入口（先全量校验再执行，支持 ``dry_run=True`` 零副作用预演）。"""
        safe_dry_run = _require_bool(dry_run, "dry_run")
        if not isinstance(operations, Mapping):
            raise MvMzError(
                f"operations must be a mapping, got {type(operations).__name__}"
            )
        unknown_keys = set(operations.keys()) - _ALLOWED_MUTATION_KEYS
        if unknown_keys:
            raise MvMzError(
                f"Unsupported operation keys: {', '.join(sorted(str(k) for k in unknown_keys))}"
            )

        # 第一阶段：全量参数校验与标准化计划构造（校验失败时零副作用）
        planned: list[dict[str, Any]] = []

        if "gold" in operations:
            amount = _require_int(
                operations["gold"], "gold", min_value=GOLD_MIN, max_value=GOLD_MAX
            )
            planned.append({"op": "set_gold", "amount": amount})

        if "move_speed" in operations:
            speed = _require_int(
                operations["move_speed"],
                "move_speed",
                min_value=MOVE_SPEED_MIN,
                max_value=MOVE_SPEED_MAX,
            )
            planned.append({"op": "set_move_speed", "speed": speed})

        if "through" in operations:
            enabled = _require_bool(operations["through"], "through")
            planned.append({"op": "set_through", "enabled": enabled})

        if "encounter_disabled" in operations:
            disabled = _require_bool(
                operations["encounter_disabled"], "encounter_disabled"
            )
            planned.append({"op": "set_encounter_disabled", "disabled": disabled})

        if "save_enabled" in operations:
            save_enabled = _require_bool(operations["save_enabled"], "save_enabled")
            planned.append({"op": "set_save_enabled", "enabled": save_enabled})

        if "menu_enabled" in operations:
            menu_enabled = _require_bool(operations["menu_enabled"], "menu_enabled")
            planned.append({"op": "set_menu_enabled", "enabled": menu_enabled})

        if "teleport" in operations:
            tp = operations["teleport"]
            if not isinstance(tp, Mapping):
                raise MvMzError("teleport must be a mapping with map_id, x, y")
            extra_tp = set(tp.keys()) - _ALLOWED_TELEPORT_KEYS
            if extra_tp:
                raise MvMzError(
                    f"Unsupported teleport keys: {', '.join(sorted(str(k) for k in extra_tp))}"
                )
            if not _ALLOWED_TELEPORT_KEYS.issubset(tp.keys()):
                raise MvMzError("teleport requires map_id, x, and y")
            planned.append(
                {
                    "op": "teleport",
                    "map_id": _require_int(
                        tp["map_id"], "teleport.map_id", min_value=ID_MIN, max_value=ID_MAX
                    ),
                    "x": _require_int(
                        tp["x"], "teleport.x", min_value=COORD_MIN, max_value=COORD_MAX
                    ),
                    "y": _require_int(
                        tp["y"], "teleport.y", min_value=COORD_MIN, max_value=COORD_MAX
                    ),
                }
            )

        if "switches" in operations:
            switches = operations["switches"]
            if not isinstance(switches, Mapping):
                raise MvMzError("switches must be a mapping of {switch_id: bool}")
            if len(switches) > BATCH_ITEM_LIMIT:
                raise MvMzError(
                    f"switches batch exceeds limit {BATCH_ITEM_LIMIT}"
                )
            parsed_switches: list[tuple[int, bool]] = []
            for raw_k, raw_v in switches.items():
                sid = _parse_positive_id_key(raw_k, "switches")
                sval = _require_bool(raw_v, f"switches[{sid}]")
                parsed_switches.append((sid, sval))
            parsed_switches.sort(key=lambda item: item[0])
            for sid, sval in parsed_switches:
                planned.append({"op": "set_switch", "switch_id": sid, "value": sval})

        if "variables" in operations:
            variables = operations["variables"]
            if not isinstance(variables, Mapping):
                raise MvMzError("variables must be a mapping of {var_id: int}")
            if len(variables) > BATCH_ITEM_LIMIT:
                raise MvMzError(
                    f"variables batch exceeds limit {BATCH_ITEM_LIMIT}"
                )
            parsed_vars: list[tuple[int, int]] = []
            for raw_k, raw_v in variables.items():
                vid = _parse_positive_id_key(raw_k, "variables")
                vval = _require_int(
                    raw_v,
                    f"variables[{vid}]",
                    min_value=VAR_INT_MIN,
                    max_value=VAR_INT_MAX,
                )
                parsed_vars.append((vid, vval))
            parsed_vars.sort(key=lambda item: item[0])
            for vid, vval in parsed_vars:
                planned.append({"op": "set_variable", "var_id": vid, "value": vval})

        if "actors" in operations:
            actors = operations["actors"]
            if not isinstance(actors, list):
                raise MvMzError("actors must be a list of stat update mappings")
            if len(actors) > BATCH_ITEM_LIMIT:
                raise MvMzError(f"actors batch exceeds limit {BATCH_ITEM_LIMIT}")
            for idx, entry in enumerate(actors):
                if not isinstance(entry, Mapping):
                    raise MvMzError(f"actors[{idx}] must be a mapping")
                extra_a = set(entry.keys()) - _ALLOWED_ACTOR_KEYS
                if extra_a:
                    raise MvMzError(
                        f"Unsupported keys in actors[{idx}]: {', '.join(sorted(str(k) for k in extra_a))}"
                    )
                if "actor_id" not in entry:
                    raise MvMzError(f"actors[{idx}] requires actor_id")
                aid = _require_int(
                    entry["actor_id"],
                    f"actors[{idx}].actor_id",
                    min_value=ID_MIN,
                    max_value=ID_MAX,
                )
                hp_val = (
                    None
                    if entry.get("hp") is None
                    else _require_int(
                        entry["hp"],
                        f"actors[{idx}].hp",
                        min_value=STAT_MIN,
                        max_value=STAT_MAX,
                    )
                )
                mp_val = (
                    None
                    if entry.get("mp") is None
                    else _require_int(
                        entry["mp"],
                        f"actors[{idx}].mp",
                        min_value=STAT_MIN,
                        max_value=STAT_MAX,
                    )
                )
                lvl_val = (
                    None
                    if entry.get("level") is None
                    else _require_int(
                        entry["level"],
                        f"actors[{idx}].level",
                        min_value=LEVEL_MIN,
                        max_value=LEVEL_MAX,
                    )
                )
                if hp_val is None and mp_val is None and lvl_val is None:
                    raise MvMzError(
                        f"actors[{idx}] must specify at least one of hp, mp, or level"
                    )
                planned.append(
                    {
                        "op": "set_actor_stats",
                        "actor_id": aid,
                        "hp": hp_val,
                        "mp": mp_val,
                        "level": lvl_val,
                    }
                )

        if "inventory" in operations:
            inv = operations["inventory"]
            if not isinstance(inv, list):
                raise MvMzError("inventory must be a list of item update mappings")
            if len(inv) > BATCH_ITEM_LIMIT:
                raise MvMzError(f"inventory batch exceeds limit {BATCH_ITEM_LIMIT}")
            for idx, entry in enumerate(inv):
                if not isinstance(entry, Mapping):
                    raise MvMzError(f"inventory[{idx}] must be a mapping")
                extra_i = set(entry.keys()) - _ALLOWED_INVENTORY_KEYS
                if extra_i:
                    raise MvMzError(
                        f"Unsupported keys in inventory[{idx}]: {', '.join(sorted(str(k) for k in extra_i))}"
                    )
                if not _ALLOWED_INVENTORY_KEYS.issubset(entry.keys()):
                    raise MvMzError(
                        f"inventory[{idx}] requires kind, item_id, and count"
                    )
                planned.append(
                    {
                        "op": "set_item",
                        "kind": _require_catalog_kind(entry["kind"]),
                        "item_id": _require_int(
                            entry["item_id"],
                            f"inventory[{idx}].item_id",
                            min_value=ID_MIN,
                            max_value=ID_MAX,
                        ),
                        "count": _require_int(
                            entry["count"],
                            f"inventory[{idx}].count",
                            min_value=ITEM_COUNT_MIN,
                            max_value=ITEM_COUNT_MAX,
                        ),
                    }
                )

        if "recover_all" in operations:
            rec = _require_bool(operations["recover_all"], "recover_all")
            if rec:
                planned.append({"op": "recover_all"})

        if safe_dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "count": len(planned),
                "planned": planned,
                "applied": [],
            }

        self._preflight_targets(planned)

        def execute(step: dict[str, Any]) -> dict[str, Any]:
            op = step["op"]
            if op == "set_gold":
                res = self.set_gold(step["amount"])
            elif op == "set_move_speed":
                res = self.set_move_speed(step["speed"])
            elif op == "set_through":
                res = self.set_through(step["enabled"])
            elif op == "set_encounter_disabled":
                res = self.set_encounter_disabled(step["disabled"])
            elif op == "set_save_enabled":
                res = self.set_save_enabled(step["enabled"])
            elif op == "set_menu_enabled":
                res = self.set_menu_enabled(step["enabled"])
            elif op == "teleport":
                res = self.teleport(step["map_id"], step["x"], step["y"])
            elif op == "set_switch":
                res = self.set_switch(step["switch_id"], step["value"])
            elif op == "set_variable":
                res = self.set_variable(step["var_id"], step["value"])
            elif op == "set_actor_stats":
                res = self.set_actor_stats(
                    step["actor_id"],
                    hp=step["hp"],
                    mp=step["mp"],
                    level=step["level"],
                )
            elif op == "set_item":
                res = self.set_item(step["kind"], step["item_id"], step["count"])
            elif op == "recover_all":
                res = self.recover_all()
            else:  # pragma: no cover - 防御性分支
                raise MvMzError(f"Unknown planned operation: {op}")
            return res

        applied: list[dict[str, Any]] = []
        for step in planned:
            try:
                res = execute(step)
            except (MvMzError, ValueError, TypeError, OverflowError) as exc:
                if not applied:
                    raise MvMzError(str(exc)) from exc
                return {
                    "ok": False, "partial": True, "dry_run": False,
                    "count": len(applied), "planned": planned, "applied": applied,
                    "failed": step, "error": str(exc),
                }
            applied.append({"op": step["op"], "result": res})

        return {
            "ok": True,
            "dry_run": False,
            "count": len(applied),
            "planned": planned,
            "applied": applied,
        }


# ----------------------------------------------------------------------
# 便携 .jct.json 预设导出（严格兼容 jizaihou.analyzer.jct_bundle v1.0）
# ----------------------------------------------------------------------


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _compute_jct_checksum(payload_without_checksum: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_json_bytes(payload_without_checksum)).hexdigest()


def _split_symbol_path(symbol_path: str) -> tuple[str, str, str]:
    cleaned = symbol_path.strip()
    parts = [p for p in _PATH_SPLIT_RE.split(cleaned) if p]
    if not parts:
        return ("", "", cleaned)
    if len(parts) == 1:
        return ("", "", parts[0])
    leaf_name = parts[-1]
    owner_class = parts[-2]
    owner_prefix = ".".join(parts[:-1])
    return (owner_prefix, owner_class, leaf_name)


def _extract_param_names(params_schema: Mapping[str, Any]) -> list[str]:
    props = params_schema.get("properties")
    if isinstance(props, Mapping):
        return sorted(str(k) for k in props.keys())
    return []


def _build_mvmz_preset_entries() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """构造 RPG Maker MV/MZ 常用状态地址与受控命令表（仅含便携相对路径）。"""
    addresses: list[dict[str, Any]] = [
        {
            "address": "$gameParty._gold",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 1,
            "writable": True,
            "summary": "队伍持有金币数 (0..999999999)",
            "language": "javascript",
            "runtime_hint": "$gameParty._gold",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gameParty", "_gold"],
        },
        {
            "address": "$gamePlayer._moveSpeed",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 2,
            "writable": True,
            "summary": "主角移动速度 (1..6)",
            "language": "javascript",
            "runtime_hint": "$gamePlayer._moveSpeed",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gamePlayer", "_moveSpeed"],
        },
        {
            "address": "$gamePlayer._through",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 3,
            "writable": True,
            "summary": "主角穿墙模式开关 (bool)",
            "language": "javascript",
            "runtime_hint": "$gamePlayer._through",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "bool",
            "pointer_chain": ["globalThis", "$gamePlayer", "_through"],
        },
        {
            "address": "$gamePlayer._x",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 4,
            "writable": True,
            "summary": "主角当前地图 X 坐标",
            "language": "javascript",
            "runtime_hint": "$gamePlayer._x",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gamePlayer", "_x"],
        },
        {
            "address": "$gamePlayer._y",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 5,
            "writable": True,
            "summary": "主角当前地图 Y 坐标",
            "language": "javascript",
            "runtime_hint": "$gamePlayer._y",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gamePlayer", "_y"],
        },
        {
            "address": "$gameMap._mapId",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 6,
            "writable": False,
            "summary": "当前所在地图 ID（切换地图请调用 $gamePlayer.reserveTransfer）",
            "language": "javascript",
            "runtime_hint": "$gameMap._mapId",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gameMap", "_mapId"],
        },
        {
            "address": "$gameSystem._encounterEnabled",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 7,
            "writable": True,
            "summary": "随机遇敌启用状态 (false 表示无遇敌)",
            "language": "javascript",
            "runtime_hint": "$gameSystem._encounterEnabled",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "bool",
            "pointer_chain": ["globalThis", "$gameSystem", "_encounterEnabled"],
        },
        {
            "address": "$gameSystem._saveEnabled",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 8,
            "writable": True,
            "summary": "系统允许存档开关",
            "language": "javascript",
            "runtime_hint": "$gameSystem._saveEnabled",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "bool",
            "pointer_chain": ["globalThis", "$gameSystem", "_saveEnabled"],
        },
        {
            "address": "$gameSystem._menuEnabled",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 9,
            "writable": True,
            "summary": "系统允许打开菜单开关",
            "language": "javascript",
            "runtime_hint": "$gameSystem._menuEnabled",
            "on_mutated": "",
            "slot_type": "cdp",
            "value_type": "bool",
            "pointer_chain": ["globalThis", "$gameSystem", "_menuEnabled"],
        },
        {
            "address": "$gameSwitches._data",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 10,
            "writable": True,
            "summary": "全局开关数组（1-based 索引，写入建议调用 $gameSwitches.setValue）",
            "language": "javascript",
            "runtime_hint": "$gameSwitches._data",
            "on_mutated": "$gameMap.requestRefresh()",
            "slot_type": "cdp",
            "value_type": "json",
            "pointer_chain": ["globalThis", "$gameSwitches", "_data"],
        },
        {
            "address": "$gameVariables._data",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 11,
            "writable": True,
            "summary": "全局变量数组（1-based 索引，写入建议调用 $gameVariables.setValue）",
            "language": "javascript",
            "runtime_hint": "$gameVariables._data",
            "on_mutated": "$gameMap.requestRefresh()",
            "slot_type": "cdp",
            "value_type": "json",
            "pointer_chain": ["globalThis", "$gameVariables", "_data"],
        },
        {
            "address": "$gameActors._data[1]._hp",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 12,
            "writable": True,
            "summary": "1 号主角当前 HP",
            "language": "javascript",
            "runtime_hint": "$gameActors._data[1]._hp",
            "on_mutated": "$gameActors.actor(1).refresh()",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gameActors", "_data", "1", "_hp"],
        },
        {
            "address": "$gameActors._data[1]._mp",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 13,
            "writable": True,
            "summary": "1 号主角当前 MP",
            "language": "javascript",
            "runtime_hint": "$gameActors._data[1]._mp",
            "on_mutated": "$gameActors.actor(1).refresh()",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gameActors", "_data", "1", "_mp"],
        },
        {
            "address": "$gameActors._data[1]._level",
            "kind": "state",
            "source_file": "js/rpg_objects.js",
            "lineno": 14,
            "writable": True,
            "summary": "1 号主角当前等级",
            "language": "javascript",
            "runtime_hint": "$gameActors._data[1]._level",
            "on_mutated": "$gameActors.actor(1).refresh()",
            "slot_type": "cdp",
            "value_type": "int",
            "pointer_chain": ["globalThis", "$gameActors", "_data", "1", "_level"],
        },
    ]

    commands: list[dict[str, Any]] = [
        {
            "name": "gainGold",
            "call_path": "$gameParty.gainGold",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {"amount": {"type": "int"}},
                "required": ["amount"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 101,
            "summary": "增减队伍持有金币",
            "language": "javascript",
            "runtime_hint": "$gameParty.gainGold(delta)",
            "effect": "memory_only",
        },
        {
            "name": "gainItem",
            "call_path": "$gameParty.gainItem",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {
                    "item": {"type": "object"},
                    "amount": {"type": "int"},
                },
                "required": ["item", "amount"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 102,
            "summary": "增减指定道具/武器/防具持有数",
            "language": "javascript",
            "runtime_hint": "$gameParty.gainItem(dataObj, delta)",
            "effect": "memory_only",
        },
        {
            "name": "setSwitchValue",
            "call_path": "$gameSwitches.setValue",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {
                    "switch_id": {"type": "int"},
                    "value": {"type": "bool"},
                },
                "required": ["switch_id", "value"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 103,
            "summary": "写入指定全局开关并触发地图刷新",
            "language": "javascript",
            "runtime_hint": "$gameSwitches.setValue(switchId, value)",
            "effect": "memory_only",
        },
        {
            "name": "setVariableValue",
            "call_path": "$gameVariables.setValue",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {
                    "var_id": {"type": "int"},
                    "value": {"type": "int"},
                },
                "required": ["var_id", "value"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 104,
            "summary": "写入指定全局变量并触发地图刷新",
            "language": "javascript",
            "runtime_hint": "$gameVariables.setValue(varId, value)",
            "effect": "memory_only",
        },
        {
            "name": "reserveTransfer",
            "call_path": "$gamePlayer.reserveTransfer",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {
                    "map_id": {"type": "int"},
                    "x": {"type": "int"},
                    "y": {"type": "int"},
                },
                "required": ["map_id", "x", "y"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 105,
            "summary": "预约传送主角到目标地图与坐标",
            "language": "javascript",
            "runtime_hint": "$gamePlayer.reserveTransfer(mapId, x, y, 0, 0)",
            "effect": "memory_only",
        },
        {
            "name": "setMoveSpeed",
            "call_path": "$gamePlayer.setMoveSpeed",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {"speed": {"type": "int"}},
                "required": ["speed"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 106,
            "summary": "设置主角移动速度 (1..6)",
            "language": "javascript",
            "runtime_hint": "$gamePlayer.setMoveSpeed(speed)",
            "effect": "memory_only",
        },
        {
            "name": "setThrough",
            "call_path": "$gamePlayer.setThrough",
            "category": "mutate",
            "params_schema": {
                "type": "object",
                "properties": {"enabled": {"type": "bool"}},
                "required": ["enabled"],
            },
            "source_file": "js/rpg_objects.js",
            "lineno": 107,
            "summary": "切换主角穿墙状态",
            "language": "javascript",
            "runtime_hint": "$gamePlayer.setThrough(enabled)",
            "effect": "memory_only",
        },
        {
            "name": "recoverAll",
            "call_path": "$gameParty.recoverAll",
            "category": "mutate",
            "params_schema": {"type": "object", "properties": {}},
            "source_file": "js/rpg_objects.js",
            "lineno": 108,
            "summary": "全队成员恢复满 HP/MP 并清除异常状态",
            "language": "javascript",
            "runtime_hint": "$gameParty.allMembers().forEach(a => a.recoverAll())",
            "effect": "memory_only",
        },
    ]

    return addresses, commands


def _build_fingerprints(
    addresses: list[dict[str, Any]],
    commands: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """按 ``jizaihou.analyzer.jct_bundle`` 规范生成结构指纹。"""
    fields_by_owner: dict[str, set[str]] = {}
    methods_by_owner: dict[str, set[str]] = {}

    addr_parsed: list[tuple[dict[str, Any], str, str, str]] = []
    for entry in addresses:
        owner_prefix, owner_class, leaf_name = _split_symbol_path(entry["address"])
        group_key = owner_prefix or owner_class
        fields_by_owner.setdefault(group_key, set()).add(leaf_name)
        addr_parsed.append((entry, group_key, owner_class, leaf_name))

    cmd_parsed: list[tuple[dict[str, Any], str, str, str]] = []
    for entry in commands:
        owner_prefix, owner_class, leaf_name = _split_symbol_path(entry["call_path"])
        group_key = owner_prefix or owner_class
        methods_by_owner.setdefault(group_key, set()).add(leaf_name)
        cmd_parsed.append((entry, group_key, owner_class, leaf_name))

    addr_fps: dict[str, dict[str, Any]] = {}
    for entry, group_key, owner_class, leaf_name in addr_parsed:
        sib_fields = sorted(fields_by_owner.get(group_key, set()) - {leaf_name})
        sib_methods = sorted(methods_by_owner.get(group_key, set()))
        addr_fps[entry["address"]] = {
            "entry_type": "address",
            "key": entry["address"],
            "owner_class": owner_class,
            "leaf_name": leaf_name,
            "sibling_fields": sib_fields,
            "sibling_methods": sib_methods,
            "param_names": [],
            "kind": entry["kind"],
            "language": entry["language"],
        }

    cmd_fps: dict[str, dict[str, Any]] = {}
    for entry, group_key, owner_class, leaf_name in cmd_parsed:
        sib_fields = sorted(fields_by_owner.get(group_key, set()))
        sib_methods = sorted(methods_by_owner.get(group_key, set()) - {leaf_name})
        cmd_fps[entry["call_path"]] = {
            "entry_type": "command",
            "key": entry["call_path"],
            "owner_class": owner_class,
            "leaf_name": leaf_name,
            "sibling_fields": sib_fields,
            "sibling_methods": sib_methods,
            "param_names": _extract_param_names(entry["params_schema"]),
            "kind": entry["category"],
            "language": entry["language"],
        }

    return addr_fps, cmd_fps


def build_mvmz_jct_bundle(
    *,
    app_name: str = "rpgmaker_mvmz",
    author: str = "zanex-dev",
    notes: str = "",
) -> dict[str, Any]:
    """生成与 ``jizaihou`` ``.jct.json`` (v1.0) 完整兼容的 RPG Maker MV/MZ 预设包。

    返回包含 ``format_version``、``meta``、``table``、``fingerprints`` 与
    SHA-256 ``checksum`` 的可序列化字典，可直接通过
    ``jizaihou.analyzer.jct_bundle.load_jct_bundle(..., verify_checksum=True)`` 校验。
    """
    safe_app_name = _require_str(app_name, "app_name", max_length=128).strip()
    if (
        not safe_app_name
        or ".." in safe_app_name
        or not _SAFE_APP_NAME_RE.fullmatch(safe_app_name)
    ):
        raise MvMzError(f"Invalid app_name for JCT bundle: {app_name!r}")
    safe_author = _require_str(author, "author", max_length=256)
    safe_notes = _require_str(notes, "notes", max_length=2048)

    addresses, commands = _build_mvmz_preset_entries()
    repo_fingerprint = hashlib.sha256(
        _canonical_json_bytes({"addresses": addresses, "commands": commands})
    ).hexdigest()
    exported_at = datetime.now(UTC).isoformat()

    table_dict: dict[str, Any] = {
        "app_name": safe_app_name,
        "root_hint": "rpgmaker_mvmz",
        "version": 1,
        "languages": ["javascript"],
        "repo_fingerprint": repo_fingerprint,
        "addresses": addresses,
        "commands": commands,
    }
    addr_fps, cmd_fps = _build_fingerprints(addresses, commands)

    payload_body: dict[str, Any] = {
        "format_version": JCT_FORMAT_VERSION,
        "meta": {
            "app_name": safe_app_name,
            "author": safe_author,
            "notes": safe_notes,
            "exported_at": exported_at,
            "table_version": 1,
            "repo_fingerprint": repo_fingerprint,
        },
        "table": table_dict,
        "fingerprints": {
            "addresses": addr_fps,
            "commands": cmd_fps,
        },
    }
    checksum = _compute_jct_checksum(payload_body)
    bundle = dict(payload_body)
    bundle["checksum"] = checksum
    return bundle
