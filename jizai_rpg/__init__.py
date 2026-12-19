"""Jizai RPG — RPG Maker VX Ace（`.rvdata2`）与 MV/MZ（CDP）自在法语义插件套件。"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

__version__ = "0.1.0"

if TYPE_CHECKING:
    from .marshal48 import (
        MarshalError,
        MarshalReader,
        MarshalWriter,
        apply_byte_patches,
        dump_marshal,
        dump_marshal_chunks,
        encode_marshal_long,
        parse_all_chunks,
        unwrap_str,
    )
    from .mvmz import MvMzCdpAdapter, MvMzError, build_mvmz_jct_bundle
    from .vxace import VXACE_SOUND_LABELS, VxAceError, VxAceWorkspace
    from .workbench_plugin import (
        PLUGIN_NAME,
        UI_PLUGIN_DIR,
        attach_to_engine,
        register_rpg_plugin,
    )

# PEP 562 懒加载映射：保持“禁用插件不导入无关子模块”与零强制 jizaihou 依赖。
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # marshal48
    "MarshalError": (".marshal48", "MarshalError"),
    "MarshalReader": (".marshal48", "MarshalReader"),
    "MarshalWriter": (".marshal48", "MarshalWriter"),
    "apply_byte_patches": (".marshal48", "apply_byte_patches"),
    "dump_marshal": (".marshal48", "dump_marshal"),
    "dump_marshal_chunks": (".marshal48", "dump_marshal_chunks"),
    "encode_marshal_long": (".marshal48", "encode_marshal_long"),
    "parse_all_chunks": (".marshal48", "parse_all_chunks"),
    "unwrap_str": (".marshal48", "unwrap_str"),
    # vxace
    "VXACE_SOUND_LABELS": (".vxace", "VXACE_SOUND_LABELS"),
    "VxAceError": (".vxace", "VxAceError"),
    "VxAceWorkspace": (".vxace", "VxAceWorkspace"),
    # mvmz
    "MvMzCdpAdapter": (".mvmz", "MvMzCdpAdapter"),
    "MvMzError": (".mvmz", "MvMzError"),
    "build_mvmz_jct_bundle": (".mvmz", "build_mvmz_jct_bundle"),
    # workbench_plugin
    "PLUGIN_NAME": (".workbench_plugin", "PLUGIN_NAME"),
    "UI_PLUGIN_DIR": (".workbench_plugin", "UI_PLUGIN_DIR"),
    "register_rpg_plugin": (".workbench_plugin", "register_rpg_plugin"),
    "attach_to_engine": (".workbench_plugin", "attach_to_engine"),
}

__all__ = [
    "PLUGIN_NAME",
    "UI_PLUGIN_DIR",
    "VXACE_SOUND_LABELS",
    "MarshalError",
    "MarshalReader",
    "MarshalWriter",
    "MvMzCdpAdapter",
    "MvMzError",
    "VxAceError",
    "VxAceWorkspace",
    "__version__",
    "apply_byte_patches",
    "attach_to_engine",
    "build_mvmz_jct_bundle",
    "dump_marshal",
    "dump_marshal_chunks",
    "encode_marshal_long",
    "parse_all_chunks",
    "register_rpg_plugin",
    "unwrap_str",
]


def __getattr__(name: str) -> Any:
    spec = _LAZY_EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = spec
    module = importlib.import_module(mod_name, __name__)
    value = getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
