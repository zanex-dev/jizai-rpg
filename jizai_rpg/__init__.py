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
    from .save_backup import (
        SaveAutoBackupStore,
        SaveBackupError,
        SaveBackupPolicy,
        SaveBackupWatcher,
        detect_save_targets,
    )
    from .vxace import VXACE_SOUND_LABELS, VxAceError, VxAceWorkspace
    from .vxace_doctor import (
        VxAceDoctorError,
        diagnose_live_process,
        diagnose_save_and_map,
        inspect_pe_laa,
        parse_errors_log,
        run_vxace_doctor,
    )
    from .vxace_live import (
        VxAceLiveError,
        VxAceLiveProbe,
        find_vxace_processes,
        resolve_readonly_game_dir,
    )
    from .vxace_map import (
        VxAceMapData,
        analyze_map_routes,
        find_shortest_path,
        load_vxace_map,
    )
    from .vxace_scout import inspect_vxace_common_events, scout_vxace_maps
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
    # vxace_map
    "VxAceMapData": (".vxace_map", "VxAceMapData"),
    "load_vxace_map": (".vxace_map", "load_vxace_map"),
    "find_shortest_path": (".vxace_map", "find_shortest_path"),
    "analyze_map_routes": (".vxace_map", "analyze_map_routes"),
    # vxace_live
    "VxAceLiveError": (".vxace_live", "VxAceLiveError"),
    "VxAceLiveProbe": (".vxace_live", "VxAceLiveProbe"),
    "find_vxace_processes": (".vxace_live", "find_vxace_processes"),
    "resolve_readonly_game_dir": (".vxace_live", "resolve_readonly_game_dir"),
    # vxace_scout
    "inspect_vxace_common_events": (".vxace_scout", "inspect_vxace_common_events"),
    "scout_vxace_maps": (".vxace_scout", "scout_vxace_maps"),
    # vxace_doctor
    "VxAceDoctorError": (".vxace_doctor", "VxAceDoctorError"),
    "inspect_pe_laa": (".vxace_doctor", "inspect_pe_laa"),
    "parse_errors_log": (".vxace_doctor", "parse_errors_log"),
    "diagnose_save_and_map": (".vxace_doctor", "diagnose_save_and_map"),
    "diagnose_live_process": (".vxace_doctor", "diagnose_live_process"),
    "run_vxace_doctor": (".vxace_doctor", "run_vxace_doctor"),
    # mvmz
    "MvMzCdpAdapter": (".mvmz", "MvMzCdpAdapter"),
    "MvMzError": (".mvmz", "MvMzError"),
    "build_mvmz_jct_bundle": (".mvmz", "build_mvmz_jct_bundle"),
    # save_backup
    "SaveAutoBackupStore": (".save_backup", "SaveAutoBackupStore"),
    "SaveBackupError": (".save_backup", "SaveBackupError"),
    "SaveBackupPolicy": (".save_backup", "SaveBackupPolicy"),
    "SaveBackupWatcher": (".save_backup", "SaveBackupWatcher"),
    "detect_save_targets": (".save_backup", "detect_save_targets"),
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
