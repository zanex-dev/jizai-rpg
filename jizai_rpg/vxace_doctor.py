"""RPG Maker VX Ace（RGSS3 / 32-bit Ruby 1.9.2）纯只读运行体检引擎。

设计原则与安全红线：
- **纯标准库洁净室**：零第三方依赖、零 `jizaihou` 强依赖、零 `ctypes` 进程内存访问、零宿主绝对路径；
- **严格只读、零写盘**：仅读取 PE 头、`errors.txt`、`.rvdata2` 存档/地图/数据库与只读进程诊断快照；
- **路径边界安全**：严格拒绝 UNC 网络路径、Windows 设备命名空间、控制字符与非法 symlink/junction；
  对 `game_dir` 只读兼容 MTool 联接包装（复用 `vxace_live.resolve_readonly_game_dir`），对具体文件与 PE 路径
  严禁跟随 symlink/junction；
- **默认探针可替换**：`diagnose_live_process` / `run_vxace_doctor` 支持注入 `process_probe` 用于纯离线单测。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import math
import ntpath
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
from typing import Any

from .marshal48 import (
    MarshalError,
    MarshalReader,
    is_nil_node,
    node_span,
    parse_all_chunks,
    resolve_link,
    unwrap_bool,
    unwrap_int,
    unwrap_str,
)
from .vxace import VxAceError
from .vxace_live import resolve_readonly_game_dir
from .vxace_map import _resolve_safe_map_file


class VxAceDoctorError(ValueError):
    """RPG Maker VX Ace 运行体检的参数、安全边界与解析错误。"""

    def __init__(self, message: str, *, code: str = "vxace_doctor_error") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 常量与告警阈值
# ---------------------------------------------------------------------------

_IMAGE_FILE_LARGE_ADDRESS_AWARE: int = 0x0020
_PE_MACHINE_NAMES: dict[int, str] = {
    0x014C: "x86",
    0x8664: "x64",
    0x01C4: "arm",
    0xAA64: "arm64",
}

_MAX_PE_FILE_BYTES: int = 256 * 1024 * 1024
_MAX_ERRORS_LOG_READ_BYTES: int = 1 * 1024 * 1024
_MAX_SAVE_FILE_BYTES: int = 64 * 1024 * 1024
_MAX_DATA_FILE_BYTES: int = 32 * 1024 * 1024
_MAX_COMMON_EVENTS_FILE_BYTES: int = 16 * 1024 * 1024
_MAX_AST_NODES_WALK: int = 2_000_000
_MAX_ERRORS_ENTRIES_CAP: int = 100
_MAX_BACKTRACE_FRAMES: int = 8
_MAX_BLOAT_KEYS: int = 8

_MIB: int = 1024 * 1024
_GIB: int = 1024 * 1024 * 1024

# 体检告警阈值
_SAVE_WARN_BYTES: int = 10 * _MIB
_SAVE_CRIT_BYTES: int = 32 * _MIB
_SAVE_WARN_OBJECTS: int = 100_000
_SAVE_WARN_AST_NODES: int = 300_000
_BLOAT_KEY_RATIO_WARN: float = 0.70
_BLOAT_KEY_MIN_SAVE_BYTES: int = 2 * _MIB

_UNIQUE_CHAR_WARN: int = 80
_UNIQUE_CHAR_CRIT: int = 150
_ACTIVE_EVENTS_WARN: int = 150
_ACTIVE_EVENTS_CRIT: int = 300
_PARALLEL_EVENTS_WARN: int = 15
_PARALLEL_EVENTS_CRIT: int = 30
_ACTIVE_PARALLEL_CE_WARN: int = 8
_ACTIVE_PARALLEL_CE_CRIT: int = 15

_GDI_WARN_HANDLES: int = 5000
_GDI_CRIT_HANDLES: int = 8000
_USER_WARN_HANDLES: int = 5000
_USER_CRIT_HANDLES: int = 8000
_MEM_WARN_RATIO: float = 0.75
_MEM_CRIT_RATIO: float = 0.90

_SAVE_CONTENT_MARKERS: frozenset[str] = frozenset(
    {"party", "system", "actors", "switches", "variables", "map", "player"}
)
_VXACE_DB_EXCLUSIONS: frozenset[str] = frozenset(
    {
        "actors.rvdata2",
        "animations.rvdata2",
        "armors.rvdata2",
        "classes.rvdata2",
        "commonevents.rvdata2",
        "dataex.rvdata2",
        "enemies.rvdata2",
        "items.rvdata2",
        "mapinfos.rvdata2",
        "skills.rvdata2",
        "states.rvdata2",
        "system.rvdata2",
        "tilesets.rvdata2",
        "troops.rvdata2",
        "weapons.rvdata2",
    }
)
_WINDOWS_RESERVED_STEMS: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

_SEVERITY_ORDER: dict[str, int] = {"critical": 0, "warn": 1, "info": 2}

# errors.txt 正则
_SEP_LINE_RE = re.compile(r"^[\s\-=*_#]{5,}$")
_TIMESTAMP_RE = re.compile(
    r"^\s*[\[\(]?\s*"
    r"(\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?)"
    r"\s*[\]\)]?\s*(?:[-–—:]\s*)?(.*)$"
)
_RGSS_SCRIPT_ERR_RE = re.compile(
    r"Script\s+['\"](?P<script>[^'\"]*)['\"]\s+line\s+(?P<line>\d+)\s*:\s*"
    r"(?P<exc>[A-Za-z][A-Za-z0-9_:]*)\s+occurred\.?",
    re.IGNORECASE,
)
_RUBY_EXC_PREFIX_RE = re.compile(
    r"^\s*(?P<exc>(?:Errno::[A-Za-z0-9_]+|Zlib::[A-Za-z0-9_]+|RGSS[A-Za-z0-9_]*|"
    r"[A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)*(?:Error|Exception|Interrupt)))\s*:\s*(?P<msg>.*)$"
)
_RUBY_EXC_PAREN_RE = re.compile(
    r"\((?P<exc>(?:Errno::[A-Za-z0-9_]+|Zlib::[A-Za-z0-9_]+|RGSS[A-Za-z0-9_]*|"
    r"[A-Z][A-Za-z0-9_]*(?:::[A-Z][A-Za-z0-9_]*)*(?:Error|Exception)))\)\s*$"
)
_BACKTRACE_LINE_RE = re.compile(
    r"^\s*(?:from\s+|#?\d+:\s*|\{\d+\}:\d+:|Script\s+['\"]|.+:\d+:in\s+['`\"])",
    re.IGNORECASE,
)

# 常见非系统 DLL 分类模式
_SYSTEM_DLL_DIR_MARKERS: tuple[str, ...] = (
    "\\windows\\system32\\",
    "\\windows\\syswow64\\",
    "\\windows\\winsxs\\",
    "\\windows\\system\\",
    "\\windows\\globalization\\",
    "\\windows\\microsoft.net\\",
)
_RGSS_RUNTIME_DLLS: frozenset[str] = frozenset(
    {
        "rgss300.dll",
        "rgss301.dll",
        "rgss302.dll",
        "rgss202e.dll",
        "rgss202j.dll",
        "rgss102e.dll",
        "rgss102j.dll",
        "rgss104e.dll",
    }
)
_RGSS_HOOK_KEYWORDS: tuple[str, ...] = (
    "rgsshook",
    "mtool",
    "rpgmakerhook",
    "rpg_hook",
    "rgss_hook",
    "translatorhook",
    "xinputhook",
    "localeemulator",
    "leproc",
    "loaderDll".lower(),
    "ntlea",
    "vnhook",
    "texthook",
)
_OVERLAY_DLL_KEYWORDS: tuple[str, ...] = (
    "gameoverlayrenderer",
    "discordhook",
    "rtsshooks",
    "rtss",
    "nvcamera",
    "nvspcap",
    "d3dgear",
    "fraps",
    "bandicam",
    "graphics-hook",
    "obs-vulkan",
    "specialk",
    "reshade",
    "medal-hook",
    "overwolf",
    "geforce",
    "msiafterburner",
)
_AV_HOOK_KEYWORDS: tuple[str, ...] = (
    "360",
    "qhsafe",
    "huorong",
    "sysdiag",
    "hrhook",
    "kaspersky",
    "klhk",
    "avast",
    "aswhook",
    "avg",
    "bitdefender",
    "atcuf",
    "mcafee",
    "symantec",
    "norton",
    "eset",
    "sophos",
    "crowdstrike",
    "umppc",
    "sentinel",
    "cylance",
    "sangfor",
    "kingsoft",
    "qqpc",
    "tguard",
    "wpscloud",
)

# 纯只读 Windows PowerShell 进程采集脚本（零 ctypes、零 Add-Type/csc、零进程内存读取）
_PS_LIVE_PROBE_SCRIPT = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$targetPidRaw = $env:JIZAI_DOCTOR_PID
$procs = @()
if ($targetPidRaw -and ($targetPidRaw -match '^\d+$')) {
    $p = Get-Process -Id ([int]$targetPidRaw) -ErrorAction SilentlyContinue
    if ($p) { $procs = @($p) }
} else {
    $procs = @(Get-Process -Name 'Game' -ErrorAction SilentlyContinue)
}
$out = @()
foreach ($p in $procs) {
    $exePath = $null
    try { $exePath = $p.MainModule.FileName } catch {}
    if (-not $exePath) {
        try {
            $cim = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $p.Id) -ErrorAction SilentlyContinue
            if ($cim) { $exePath = $cim.ExecutablePath }
        } catch {}
    }
    $mods = @()
    try {
        foreach ($m in $p.Modules) {
            if ($m -and $m.FileName) { $mods += [string]$m.FileName }
        }
    } catch {}
    $out += [ordered]@{
        pid = [int]$p.Id
        name = [string]$p.ProcessName
        exe_path = $exePath
        private_bytes = [int64]$p.PrivateMemorySize64
        virtual_bytes = [int64]$p.VirtualMemorySize64
        working_set_bytes = [int64]$p.WorkingSet64
        handle_count = [int]$p.HandleCount
        gdi_handles = $null
        user_handles = $null
        modules = $mods
    }
}
if ($out.Count -eq 0) {
    '[]'
} else {
    ConvertTo-Json -InputObject $out -Depth 4 -Compress
}
"""


# ---------------------------------------------------------------------------
# 路径与基础类型安全校验
# ---------------------------------------------------------------------------


def _is_bool_strict(value: Any) -> bool:
    return type(value) is bool


def _is_int_strict(value: Any) -> bool:
    return type(value) is int


def _is_unc_or_device_path(text: str) -> bool:
    """拦截 Windows UNC 网络路径与设备命名空间前缀。"""
    if len(text) >= 2 and text[0] in ("\\", "/") and text[1] in ("\\", "/"):
        return True
    norm = text.replace("/", "\\").lower()
    return (
        norm.startswith("\\\\")
        or norm.startswith("\\\\?\\")
        or norm.startswith("\\\\?\\unc\\")
        or norm.startswith("\\\\.\\")
    )


def _is_link_or_junction(path: Path) -> bool:
    """判断路径是否为符号链接或 Windows NTFS 目录联接（Junction）。"""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            return bool(is_junction())
        except OSError:
            return True
    return False


def _validate_local_path_text(raw_path: Any, *, field: str) -> str:
    if isinstance(raw_path, str):
        text = raw_path
    elif isinstance(raw_path, os.PathLike):
        fspath = os.fspath(raw_path)
        if not isinstance(fspath, str):
            raise VxAceDoctorError(
                f"{field} must be a str or str-PathLike, got {type(raw_path).__name__}",
                code="invalid_path",
            )
        text = fspath
    else:
        raise VxAceDoctorError(
            f"{field} must be a Path or str, got {type(raw_path).__name__}",
            code="invalid_path",
        )

    text = text.strip()
    if not text:
        raise VxAceDoctorError(f"{field} must be a non-empty path", code="invalid_path")
    if "\x00" in text or any(ord(ch) < 32 for ch in text):
        raise VxAceDoctorError(
            f"{field} contains illegal control characters: {text!r}",
            code="invalid_path",
        )
    if _is_unc_or_device_path(text):
        raise VxAceDoctorError(
            f"{field} must not be a UNC or device path: {text!r}",
            code="unsafe_path",
        )
    return text


def _assert_no_link_on_file_and_parent(raw_path: Path, *, field: str) -> None:
    if _is_link_or_junction(raw_path):
        raise VxAceDoctorError(
            f"{field} must not be a symlink or junction: {raw_path}",
            code="symlink_not_allowed",
        )
    parent = raw_path.parent
    if parent != raw_path:
        try:
            if os.path.lexists(parent) and _is_link_or_junction(parent):
                raise VxAceDoctorError(
                    f"{field} parent must not be a symlink or junction: {parent}",
                    code="symlink_not_allowed",
                )
        except VxAceDoctorError:
            raise
        except OSError as exc:
            raise VxAceDoctorError(
                f"Cannot inspect {field} parent: {exc}",
                code="invalid_path",
            ) from None


def _assert_no_link_in_rel_chain(base_dir: Path, target_path: Path, *, field: str) -> None:
    try:
        rel_parts = target_path.relative_to(base_dir).parts
    except ValueError:
        raise VxAceDoctorError(
            f"{field} escapes base directory: {target_path}",
            code="path_escape",
        ) from None
    cur = base_dir
    for part in rel_parts:
        cur = cur / part
        try:
            exists_link = os.path.lexists(cur)
        except OSError as exc:
            raise VxAceDoctorError(f"Cannot inspect {field}: {exc}", code="invalid_path") from None
        if exists_link and _is_link_or_junction(cur):
            raise VxAceDoctorError(
                f"{field} must not traverse symlink or junction: {cur}",
                code="symlink_not_allowed",
            )


def _validate_single_rvdata2_name(name: Any, *, field: str = "save_name") -> str:
    if not isinstance(name, str) or not name:
        raise VxAceDoctorError(f"{field} must be a non-empty string", code="invalid_argument")
    if name.strip() != name:
        raise VxAceDoctorError(
            f"{field} must not have leading or trailing whitespace: {name!r}",
            code="invalid_argument",
        )
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise VxAceDoctorError(
            f"{field} contains illegal control characters: {name!r}",
            code="invalid_argument",
        )
    if "/" in name or "\\" in name or ":" in name or ".." in name or name.startswith(".") or name.endswith("."):
        raise VxAceDoctorError(
            f"{field} must be a safe single filename: {name!r}",
            code="invalid_argument",
        )
    if Path(name).name != name:
        raise VxAceDoctorError(f"{field} must be a bare filename: {name!r}", code="invalid_argument")
    if Path(name).stem.lower() in _WINDOWS_RESERVED_STEMS:
        raise VxAceDoctorError(
            f"{field} uses a reserved device name: {name!r}",
            code="invalid_argument",
        )
    if not name.lower().endswith(".rvdata2") or len(name) <= len(".rvdata2"):
        raise VxAceDoctorError(
            f"{field} must end with '.rvdata2': {name!r}",
            code="invalid_argument",
        )
    return name


def _resolve_doctor_game_dir(raw_game_dir: Path | str) -> dict[str, Any]:
    """只读安全解析游戏根目录：拒绝 UNC/设备路径与非法软链，兼容合法 MTool 联接包装。

    返回 `{"input_dir": Path, "resolved_game_dir": Path, "via_symlink_wrapper": bool}`。
    """
    text = _validate_local_path_text(raw_game_dir, field="game_dir")
    try:
        expanded = Path(text).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise VxAceDoctorError(f"Invalid game_dir: {exc}", code="invalid_path") from None
    if _is_unc_or_device_path(str(expanded)):
        raise VxAceDoctorError(
            f"game_dir expanded to UNC or device path: {expanded!r}",
            code="unsafe_path",
        )
    try:
        exists_link = os.path.lexists(expanded)
    except OSError as exc:
        raise VxAceDoctorError(f"Cannot inspect game_dir: {exc}", code="invalid_path") from None
    if not exists_link:
        raise VxAceDoctorError(f"game_dir not found: {expanded}", code="file_not_found")

    # 优先走只读 MTool 联接兼容解析（仅接受指向本机真实 VX Ace 根目录的联接）
    ro_info = resolve_readonly_game_dir(expanded)
    if ro_info is not None:
        resolved = Path(ro_info["resolved_game_dir"])
        if _is_unc_or_device_path(str(resolved)):
            raise VxAceDoctorError(
                f"game_dir resolved to UNC or device path: {resolved!r}",
                code="unsafe_path",
            )
        return {
            "input_dir": Path(ro_info["game_dir"]),
            "resolved_game_dir": resolved,
            "via_symlink_wrapper": bool(ro_info["via_symlink_wrapper"]),
        }

    # 非 VX Ace 联接包装：严格拦截任意 symlink / junction
    if _is_link_or_junction(expanded):
        raise VxAceDoctorError(
            f"game_dir must not be a symlink or junction: {expanded}",
            code="symlink_not_allowed",
        )
    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise VxAceDoctorError(f"Failed to resolve game_dir: {exc}", code="invalid_path") from None
    if _is_unc_or_device_path(str(resolved)):
        raise VxAceDoctorError(
            f"game_dir resolved to UNC or device path: {resolved!r}",
            code="unsafe_path",
        )
    if _is_link_or_junction(resolved):
        raise VxAceDoctorError(
            f"game_dir must not be a symlink or junction: {resolved}",
            code="symlink_not_allowed",
        )
    if not resolved.is_dir():
        raise VxAceDoctorError(f"game_dir is not a directory: {resolved}", code="invalid_path")
    return {
        "input_dir": resolved,
        "resolved_game_dir": resolved,
        "via_symlink_wrapper": False,
    }


def _norm_path_key(path_text: str) -> str:
    return os.path.normcase(os.path.normpath(path_text))


# ---------------------------------------------------------------------------
# 1. PE 4GB LAA 检查
# ---------------------------------------------------------------------------


def inspect_pe_laa(exe_path: Path | str) -> dict[str, Any]:
    """纯 stdlib 只读解析 PE 头 `Characteristics & 0x0020`，判断 32 位 `Game.exe` 是否开启 4GB LAA。"""
    text = _validate_local_path_text(exe_path, field="exe_path")
    try:
        expanded = Path(text).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise VxAceDoctorError(f"Invalid exe_path: {exc}", code="invalid_path") from None
    if _is_unc_or_device_path(str(expanded)):
        raise VxAceDoctorError(
            f"exe_path expanded to UNC or device path: {expanded!r}",
            code="unsafe_path",
        )
    try:
        exists_link = os.path.lexists(expanded)
    except OSError as exc:
        raise VxAceDoctorError(f"Cannot inspect exe_path: {exc}", code="invalid_path") from None
    if not exists_link:
        raise VxAceDoctorError(f"Executable not found: {expanded}", code="file_not_found")

    _assert_no_link_on_file_and_parent(expanded, field="exe_path")

    try:
        st = expanded.lstat()
    except OSError as exc:
        raise VxAceDoctorError(f"Cannot stat exe_path: {exc}", code="invalid_path") from None
    if not stat.S_ISREG(st.st_mode):
        raise VxAceDoctorError(f"exe_path is not a regular file: {expanded}", code="invalid_path")

    file_size = st.st_size
    if file_size > _MAX_PE_FILE_BYTES:
        raise VxAceDoctorError(
            f"Executable exceeds max allowed size ({_MAX_PE_FILE_BYTES} bytes): {file_size}",
            code="file_too_large",
        )

    try:
        resolved = expanded.resolve(strict=True)
    except OSError as exc:
        raise VxAceDoctorError(f"Failed to resolve exe_path: {exc}", code="invalid_path") from None
    if _is_unc_or_device_path(str(resolved)):
        raise VxAceDoctorError(
            f"exe_path resolved to UNC or device path: {resolved!r}",
            code="unsafe_path",
        )

    try:
        with open(resolved, "rb") as fh:
            dos_header = fh.read(64)
            if len(dos_header) < 64 or dos_header[:2] != b"MZ":
                raise VxAceDoctorError(
                    f"Not a valid MZ/PE executable: {resolved.name}",
                    code="invalid_pe",
                )
            e_lfanew = struct.unpack_from("<I", dos_header, 0x3C)[0]
            if e_lfanew < 64 or e_lfanew + 24 > file_size:
                raise VxAceDoctorError(
                    f"PE header offset e_lfanew out of bounds ({e_lfanew}) in {resolved.name}",
                    code="invalid_pe",
                )
            fh.seek(e_lfanew)
            pe_hdr = fh.read(24)
            if len(pe_hdr) < 24 or pe_hdr[:4] != b"PE\x00\x00":
                raise VxAceDoctorError(
                    f"Missing PE signature in {resolved.name}",
                    code="invalid_pe",
                )
            (
                machine,
                _num_sections,
                _timestamp,
                _ptr_sym,
                _num_syms,
                opt_header_size,
                characteristics,
            ) = struct.unpack_from("<HHIIIHH", pe_hdr, 4)

            pe_format = "unknown"
            if opt_header_size >= 2 and e_lfanew + 26 <= file_size:
                opt_magic_bytes = fh.read(2)
                if len(opt_magic_bytes) == 2:
                    opt_magic = struct.unpack("<H", opt_magic_bytes)[0]
                    if opt_magic == 0x010B:
                        pe_format = "PE32"
                    elif opt_magic == 0x020B:
                        pe_format = "PE32+"
    except VxAceDoctorError:
        raise
    except OSError as exc:
        raise VxAceDoctorError(f"Failed to read PE header: {exc}", code="invalid_pe") from None

    machine_name = _PE_MACHINE_NAMES.get(machine, f"0x{machine:04x}")
    is_32bit = (machine == 0x014C) or (pe_format == "PE32")
    laa_enabled = bool(characteristics & _IMAGE_FILE_LARGE_ADDRESS_AWARE)
    va_limit_gb: int | None = (4 if laa_enabled else 2) if is_32bit else None

    return {
        "found": True,
        "valid_pe": True,
        "path": str(resolved),
        "file_size": file_size,
        "machine": machine,
        "machine_name": machine_name,
        "pe_format": pe_format,
        "is_32bit": is_32bit,
        "characteristics": characteristics,
        "characteristics_hex": f"0x{characteristics:04x}",
        "laa_enabled": laa_enabled,
        "va_limit_gb": va_limit_gb,
        "needs_laa_patch": bool(is_32bit and not laa_enabled),
    }


# ---------------------------------------------------------------------------
# 2. errors.txt 日志解析与根因中文归因
# ---------------------------------------------------------------------------


def _score_decoded_text(text: str, enc: str) -> int:
    """对 CP932 与 GBK 均能解码成功的字节流做轻量字符集启发式打分，减少日文/中文重叠误判。"""
    score = 0
    kana_cnt = 0
    half_kana_cnt = 0
    cjk_cnt = 0
    for ch in text:
        code = ord(ch)
        if 0x3040 <= code <= 0x30FF:
            kana_cnt += 1
        elif 0xFF61 <= code <= 0xFF9F:
            half_kana_cnt += 1
        elif 0x4E00 <= code <= 0x9FFF:
            cjk_cnt += 1
        elif 0xE000 <= code <= 0xF8FF or ch == "\ufffd":
            score -= 50
    if enc == "cp932":
        score += kana_cnt * 6 - half_kana_cnt * 4 + cjk_cnt
    else:
        # GBK/GB18030 解出大量纯中文常见字且不含半角片假名噪点时优先
        score += cjk_cnt * 3 - kana_cnt * 2
    return score


def _decode_errors_text(raw: bytes) -> tuple[str, str]:
    """按 UTF-8(含 BOM) → CP932 / GB18030 / GBK 容错解码日志字节，兼容日文与中文编码消歧。"""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue

    candidates: list[tuple[int, str, str]] = []
    for enc in ("cp932", "gb18030", "gbk"):
        try:
            decoded = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        candidates.append((_score_decoded_text(decoded, enc), enc, decoded))
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, best_enc, best_text = candidates[0]
        return best_text, best_enc
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def _classify_error_cause(
    exception_class: str | None,
    message: str,
    backtrace: Sequence[str],
) -> tuple[str, str, str]:
    """返回 `(cause_code, diagnosis_zh, suggestion_zh)`。"""
    exc_low = (exception_class or "").strip().lower()
    msg_low = message.strip().lower()
    joined = f"{exc_low} {msg_low} {' '.join(backtrace[:4]).lower()}"

    if exc_low == "fibererror" or "fibererror" in exc_low or "dead fiber" in msg_low or "double resume" in msg_low:
        return (
            "fiber_error",
            "Ruby 协程（Fiber）异常中断或重复恢复，常见于切图/读档瞬间并行事件或脚本重入冲突。",
            "检查当前地图并行事件及常用脚本中的 Fiber#resume 逻辑；避免在并行处理高峰期频繁快速切图或读档。",
        )

    if exc_low == "nomemoryerror" or (
        ("rgsserror" in exc_low or not exc_low)
        and (
            "failed to create bitmap" in msg_low
            or "out of memory" in msg_low
            or "not enough memory" in msg_low
            or "memory" in msg_low
        )
    ):
        return (
            "memory_or_bitmap_exhausted",
            "RGSS3 内存或 GDI 位图句柄耗尽（经典 32 位 2GB 虚拟内存上限或位图泄漏）。",
            "为 Game.exe 开启 4GB LAA 补丁、降低高密地图角色立绘/位图切换压力，并排查未 dispose 的位图插件。",
        )

    if "rgsserror" in exc_low and (
        "disposed" in msg_low
        or "disposed bitmap" in joined
        or "disposed sprite" in joined
        or "disposed window" in joined
        or "disposed viewport" in joined
    ):
        return (
            "rgss_disposed_resource",
            "脚本访问了已销毁的 RGSS 图形对象（disposed bitmap/sprite/window/viewport），多由场景切换清理顺序错误或插件冲突引起。",
            "对照堆栈首帧脚本检查 dispose 后是否残留引用，或在释放前补充 `disposed?` 防护判断。",
        )

    if "rgsserror" in exc_low:
        return (
            "rgss_error",
            "RGSS3 引擎底层图形/音频资源或原生接口调用异常。",
            "检查报错脚本行传入的位图尺寸、色深与资源完整性，并确认未触及 GDI/内存上限。",
        )

    if exc_low == "nomethoderror" or "undefined method" in msg_low:
        if "nil:nilclass" in msg_low or "for nil" in msg_low:
            return (
                "no_method_on_nil",
                "空对象（nil）方法调用异常，常见于旧存档与新版脚本/数据库不兼容、缺少对象初始化或 Mod 补丁顺序异常。",
                "确认存档与当前游戏版本匹配，按堆栈脚本行检查缺失对象字段或改用新开档/兼容补丁。",
            )
        return (
            "no_method_error",
            "调用了未定义的 Ruby 方法，常见于脚本版本不一致、依赖插件缺失或补丁覆盖冲突。",
            "按报错脚本位置核对前置依赖脚本是否完整加载、顺序是否正确。",
        )

    if exc_low in ("nameerror", "typeerror", "argumenterror") or exc_low.endswith(("nameerror", "typeerror", "argumenterror")):
        return (
            "script_type_or_name_error",
            f"脚本出现 {exception_class or '类型/名称'} 异常，常见于插件参数签名冲突或旧存档字段类型变化。",
            "检查堆栈顶层脚本与近期新增补丁/汉化插件的兼容性与加载顺序。",
        )

    if exc_low.startswith("errno::enoent") or "no such file or directory" in msg_low or "cannot find" in msg_low:
        return (
            "missing_asset",
            "缺失必需的游戏资源或数据文件（图片、音频或 Data/*.rvdata2）。",
            "检查游戏压缩包是否完整解压、目录路径是否存在编码乱码或被杀毒软件误删文件。",
        )

    if exc_low == "systemstackerror" or "stack level too deep" in msg_low:
        return (
            "stack_overflow",
            "调用栈溢出（无限递归），常见于脚本 `alias` 被重复加载或公共事件循环调用自身。",
            "排查是否有重复安装的脚本补丁（导致 alias 链成环）或缺少退出条件的递归事件。",
        )

    if (
        exc_low in ("eoferror", "marshalerror")
        or exc_low.startswith("zlib::")
        or "marshal" in msg_low
        or "incompatible marshal" in msg_low
    ):
        return (
            "corrupt_marshal_or_stream",
            "存档或数据文件 Marshal/压缩流损坏或被截断。",
            "尝试从自动备份快照恢复最近一份健康的存档，避免继续覆盖损坏文件。",
        )

    return (
        "unknown_error",
        f"捕获到运行时异常（{exception_class or '未识别异常类'}），需结合报错堆栈进一步定位。",
        "根据堆栈前几帧定位对应脚本名与行号，排查关联插件、事件或资源状态。",
    )


def _split_error_blocks(text: str) -> list[list[str]]:
    """将 `errors.txt` 拆分为多条独立异常日志块。"""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[list[str]] = []
    cur: list[str] = []
    cur_has_exc = False

    def flush() -> None:
        nonlocal cur, cur_has_exc
        while cur and not cur[0].strip():
            cur.pop(0)
        while cur and not cur[-1].strip():
            cur.pop()
        if cur:
            blocks.append(cur)
        cur = []
        cur_has_exc = False

    blank_run = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            blank_run += 1
            if cur:
                cur.append("")
            continue

        if _SEP_LINE_RE.match(stripped):
            flush()
            blank_run = 0
            continue

        is_ts = _TIMESTAMP_RE.match(stripped) is not None
        is_star_err = stripped.startswith("*Error")
        is_script_err = _RGSS_SCRIPT_ERR_RE.search(stripped) is not None
        is_exc_prefix = _RUBY_EXC_PREFIX_RE.match(stripped) is not None or stripped.startswith("Exception :")

        if cur and (
            is_ts
            or is_star_err
            or (cur_has_exc and (is_script_err or (is_exc_prefix and blank_run > 0)))
            or (cur_has_exc and blank_run >= 2)
        ):
            flush()

        cur.append(line.rstrip())
        blank_run = 0
        if is_script_err or is_exc_prefix or _RUBY_EXC_PAREN_RE.search(stripped):
            cur_has_exc = True

    flush()
    return blocks


def _parse_single_error_block(lines: list[str]) -> dict[str, Any] | None:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return None

    timestamp: str | None = None
    exception_class: str | None = None
    script_location: str | None = None
    message_parts: list[str] = []
    backtrace: list[str] = []
    in_backtrace = False

    for raw_line in non_empty:
        line = raw_line.strip()
        if not line:
            continue

        if timestamp is None:
            m_ts = _TIMESTAMP_RE.match(line)
            if m_ts:
                timestamp = m_ts.group(1).strip()
                rest = m_ts.group(2).strip()
                if not rest:
                    continue
                line = rest
            elif line.startswith("*Error"):
                m_inline_ts = re.search(r"(\d{4}[-/]\d{2}[-/]\d{2}[ T]\d{2}:\d{2}:\d{2})", line)
                if m_inline_ts:
                    timestamp = m_inline_ts.group(1)
                continue

        if line.lower() in ("backtrace:", "backtrace", "stack trace:", "traceback:", "trace:"):
            in_backtrace = True
            continue

        m_exc_field = re.match(r"^Exception\s*:\s*([A-Za-z_][A-Za-z0-9_:]*)(?:\s+(.*))?$", line)
        if m_exc_field and exception_class is None:
            exception_class = m_exc_field.group(1)
            extra = (m_exc_field.group(2) or "").strip()
            if extra:
                message_parts.append(extra[:240])
            continue

        if in_backtrace and line.startswith("[") and line.endswith("]"):
            try:
                parsed_frames = json.loads(line)
            except (ValueError, TypeError):
                parsed_frames = None
            if isinstance(parsed_frames, list):
                for fr in parsed_frames:
                    if len(backtrace) >= _MAX_BACKTRACE_FRAMES:
                        break
                    if isinstance(fr, str) and fr.strip():
                        backtrace.append(fr.strip()[:240])
                if script_location is None and backtrace:
                    script_location = backtrace[0]
                continue

        m_rgss = _RGSS_SCRIPT_ERR_RE.search(line)
        if m_rgss and exception_class is None:
            exception_class = m_rgss.group("exc")
            script_location = f"Script '{m_rgss.group('script')}' line {m_rgss.group('line')}"
            continue

        if not in_backtrace:
            m_pref = _RUBY_EXC_PREFIX_RE.match(line)
            if m_pref and exception_class is None:
                exception_class = m_pref.group("exc")
                msg = m_pref.group("msg").strip()
                if msg:
                    message_parts.append(msg)
                continue

            m_paren = _RUBY_EXC_PAREN_RE.search(line)
            if m_paren and exception_class is None:
                exception_class = m_paren.group("exc")
                # 此类行同时含脚本帧与错误消息
                if len(backtrace) < _MAX_BACKTRACE_FRAMES:
                    backtrace.append(line[:240])
                msg_before = line[: m_paren.start()].strip()
                if ": " in msg_before:
                    message_parts.append(msg_before.split(": ", 1)[1].strip())
                else:
                    message_parts.append(msg_before)
                in_backtrace = True
                continue

        if in_backtrace or _BACKTRACE_LINE_RE.match(raw_line):
            in_backtrace = True
            if len(backtrace) < _MAX_BACKTRACE_FRAMES:
                backtrace.append(line[:240])
            continue

        if len(message_parts) < 3:
            message_parts.append(line[:240])
        elif len(backtrace) < _MAX_BACKTRACE_FRAMES:
            backtrace.append(line[:240])

    # 仅含孤立时间戳或纯噪声无异常/消息时忽略
    if exception_class is None and not message_parts and not backtrace:
        return None

    message = " | ".join(part for part in message_parts if part)[:300]
    cause_code, diagnosis_zh, suggestion_zh = _classify_error_cause(
        exception_class,
        message,
        backtrace,
    )
    return {
        "timestamp": timestamp,
        "exception_class": exception_class,
        "script_location": script_location,
        "message": message,
        "backtrace": backtrace,
        "cause_code": cause_code,
        "diagnosis_zh": diagnosis_zh,
        "suggestion_zh": suggestion_zh,
    }


def parse_errors_log(game_dir: Path | str, *, max_entries: int = 5) -> dict[str, Any]:
    """只读解析 VX Ace 游戏根目录 `errors.txt`（容错 UTF-8 / CP932 / GBK），按最近优先返回报错与中文归因。"""
    if not _is_int_strict(max_entries) or not (1 <= max_entries <= _MAX_ERRORS_ENTRIES_CAP):
        raise VxAceDoctorError(
            f"max_entries must be an int in 1..{_MAX_ERRORS_ENTRIES_CAP}, got {max_entries!r}",
            code="invalid_argument",
        )

    dir_info = _resolve_doctor_game_dir(game_dir)
    resolved_game_dir: Path = dir_info["resolved_game_dir"]
    input_dir: Path = dir_info["input_dir"]

    candidate_roots: list[Path] = [resolved_game_dir]
    if dir_info["via_symlink_wrapper"] and input_dir != resolved_game_dir and not _is_link_or_junction(input_dir):
        candidate_roots.append(input_dir)

    target_path: Path | None = None
    for root in candidate_roots:
        raw_err = root / "errors.txt"
        if os.path.lexists(raw_err):
            if _is_link_or_junction(raw_err):
                raise VxAceDoctorError(
                    f"errors.txt must not be a symlink or junction: {raw_err}",
                    code="symlink_not_allowed",
                )
            resolved_err = raw_err.resolve(strict=True)
            if resolved_err.parent != root.resolve(strict=True):
                raise VxAceDoctorError(
                    f"errors.txt escapes game directory: {raw_err}",
                    code="path_escape",
                )
            target_path = resolved_err
            break

    if target_path is None:
        return {
            "exists": False,
            "path": str(resolved_game_dir / "errors.txt"),
            "encoding": None,
            "file_size": 0,
            "truncated_read": False,
            "total_entries": 0,
            "entries": [],
            "latest": None,
        }

    try:
        st = target_path.lstat()
    except OSError as exc:
        raise VxAceDoctorError(f"Cannot stat errors.txt: {exc}", code="invalid_path") from None
    if not stat.S_ISREG(st.st_mode):
        raise VxAceDoctorError(f"errors.txt is not a regular file: {target_path}", code="invalid_path")

    file_size = st.st_size
    truncated_read = file_size > _MAX_ERRORS_LOG_READ_BYTES
    try:
        with open(target_path, "rb") as fh:
            if truncated_read:
                fh.seek(file_size - _MAX_ERRORS_LOG_READ_BYTES)
                raw = fh.read(_MAX_ERRORS_LOG_READ_BYTES)
                # 丢弃可能截断的首行残片
                nl = raw.find(b"\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
    except OSError as exc:
        raise VxAceDoctorError(f"Failed to read errors.txt: {exc}", code="invalid_path") from None

    text, encoding = _decode_errors_text(raw)
    blocks = _split_error_blocks(text)
    parsed_entries: list[dict[str, Any]] = []
    for block in blocks:
        item = _parse_single_error_block(block)
        if item is not None:
            parsed_entries.append(item)

    # 日志默认末尾为最新，取末尾 max_entries 条并按最近优先排列
    recent = list(reversed(parsed_entries[-max_entries:]))
    return {
        "exists": True,
        "path": str(target_path),
        "encoding": encoding,
        "file_size": file_size,
        "truncated_read": truncated_read,
        "total_entries": len(parsed_entries),
        "entries": recent,
        "latest": recent[0] if recent else None,
    }


# ---------------------------------------------------------------------------
# 3. 存档膨胀、高密地图、并行事件与缩放状态诊断
# ---------------------------------------------------------------------------


def _strip_wrappers(node: Any, reader: MarshalReader) -> Any:
    cur = resolve_link(node, reader)
    while isinstance(cur, tuple) and cur:
        tag = cur[0]
        if tag in ("USERCLASS", "EXTENDED"):
            cur = resolve_link(cur[2], reader)
        elif tag == "IVAR" and isinstance(cur[1], tuple) and cur[1] and cur[1][0] != "STR":
            cur = resolve_link(cur[1], reader)
        else:
            break
    return cur


def _hash_key_name(key_node: Any, reader: MarshalReader) -> str | None:
    rk = resolve_link(key_node, reader)
    if isinstance(rk, tuple) and rk:
        if rk[0] == "SYM":
            return rk[1]
        if rk[0] in ("STR", "IVAR"):
            return unwrap_str(rk, reader)[0]
    return None


def _hash_lookup_key(hash_node: Any, key_name: str, reader: MarshalReader) -> Any:
    node = _strip_wrappers(hash_node, reader)
    if not (isinstance(node, tuple) and node and node[0] == "HASH"):
        return None
    for k, v in node[1]:
        if _hash_key_name(k, reader) == key_name:
            return v
    return None


def _count_ast_nodes(root: Any, *, cap: int = _MAX_AST_NODES_WALK) -> tuple[int, bool]:
    """非递归统计 AST 子树节点数（不跟随 `LINK`，带上限防极端嵌套卡顿）。"""
    count = 0
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, tuple) or not node:
            continue
        count += 1
        if count >= cap:
            return count, True
        tag = node[0]
        if tag == "OBJ":
            stack.extend(node[2].values())
        elif tag == "ARRAY":
            stack.extend(node[1])
        elif tag == "HASH":
            if node[7]:
                stack.append(node[8])
            for k, v in node[1]:
                stack.append(k)
                stack.append(v)
        elif tag == "IVAR":
            stack.extend(node[2].values())
            stack.append(node[1])
        elif tag in ("USERCLASS", "EXTENDED", "USERMARSHAL", "DATA"):
            stack.append(node[2])
        elif tag == "STRUCT":
            stack.extend(node[2].values())
    return count, False


def _node_label(node: Any, reader: MarshalReader) -> str:
    resolved = _strip_wrappers(node, reader)
    if not (isinstance(resolved, tuple) and resolved):
        return "unknown"
    tag = resolved[0]
    if tag in ("OBJ", "USERDEF", "USERMARSHAL", "STRUCT", "DATA"):
        return str(resolved[1])
    return str(tag)


def _decode_ruby_float(node: Any, reader: MarshalReader) -> float | None:
    resolved = _strip_wrappers(node, reader)
    if isinstance(resolved, tuple) and resolved:
        if resolved[0] == "INT":
            return float(resolved[1])
        if resolved[0] == "FLOAT":
            raw = resolved[1]
            if isinstance(raw, (bytes, bytearray)):
                text = raw.split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
                try:
                    val = float(text)
                    if math.isfinite(val):
                        return val
                except ValueError:
                    return None
    return None


def _detect_zoom_mode(contents_hash: Any, sr: MarshalReader) -> dict[str, Any]:
    """检测常见 VX Ace 地图缩放标志（`@zoom_mode` / `@map_zoom` / `@zoom_x` / `@zoom_scale`）。"""
    containers: list[tuple[str, Any]] = []
    for key in ("map", "system", "screen", "player"):
        raw = _hash_lookup_key(contents_hash, key, sr)
        obj = resolve_link(raw, sr)
        if isinstance(obj, tuple) and obj and obj[0] == "OBJ":
            containers.append((key, obj[2]))

    # 1. 优先显式 @zoom_mode / @map_zoom_mode
    for cname, ivars in containers:
        for field in ("@zoom_mode", "@map_zoom_mode", "@map_zoom"):
            if field not in ivars:
                continue
            vnode = ivars[field]
            bval = unwrap_bool(vnode, sr)
            if bval is not None:
                return {"enabled": bool(bval), "source": f"{cname}.{field}", "value": bool(bval)}
            ival = unwrap_int(vnode, sr)
            if ival is not None:
                # 0 为关闭，100 为常见百分比缩放脚本（如 ZoomMap）的 100% 原比例未缩放
                return {"enabled": ival not in (0, 100), "source": f"{cname}.{field}", "value": ival}
            fval = _decode_ruby_float(vnode, sr)
            if fval is not None:
                return {"enabled": not math.isclose(fval, 1.0, abs_tol=1e-4) and fval > 0, "source": f"{cname}.{field}", "value": fval}
            sval = unwrap_str(vnode, sr)[0]
            if sval is not None:
                low = sval.strip().lower()
                enabled = bool(low) and low not in ("0", "false", "off", "none", "normal")
                return {"enabled": enabled, "source": f"{cname}.{field}", "value": sval}

    # 2. 次选显式非默认缩放倍率 @zoom_x / @zoom_y / @zoom / screen.@zoom_scale
    for cname, ivars in containers:
        fields = ("@zoom_scale",) if cname == "screen" else ("@zoom_x", "@zoom_y", "@zoom")
        for field in fields:
            if field not in ivars:
                continue
            fval = _decode_ruby_float(ivars[field], sr)
            if fval is not None and fval > 0 and not math.isclose(fval, 1.0, abs_tol=1e-3):
                return {"enabled": True, "source": f"{cname}.{field}", "value": fval}

    return {"enabled": False, "source": None, "value": None}


def _extract_switches_dict(contents_hash: Any, sr: MarshalReader) -> dict[int, bool]:
    sw_obj = resolve_link(_hash_lookup_key(contents_hash, "switches", sr), sr)
    if not (isinstance(sw_obj, tuple) and sw_obj and sw_obj[0] == "OBJ"):
        return {}
    data_node = _strip_wrappers(sw_obj[2].get("@data"), sr)
    out: dict[int, bool] = {}
    if not (isinstance(data_node, tuple) and data_node):
        return out
    if data_node[0] == "ARRAY":
        for idx, elem in enumerate(data_node[1]):
            if idx == 0:
                continue
            b = unwrap_bool(elem, sr)
            if b is not None:
                out[idx] = bool(b)
    elif data_node[0] == "HASH":
        for k, v in data_node[1]:
            sid = unwrap_int(k, sr)
            if sid is None or sid <= 0:
                continue
            b = unwrap_bool(v, sr)
            if b is not None:
                out[sid] = bool(b)
    return out


def _resolve_target_save_path(
    resolved_game_dir: Path,
    save_name: str | None,
) -> Path | None:
    """安全定位目标 `.rvdata2` 存档（支持 `Save/` 与根布局，严格拒绝 symlink/junction）。"""
    save_subdir = resolved_game_dir / "Save"
    search_dirs: list[Path] = []
    if os.path.lexists(save_subdir):
        if _is_link_or_junction(save_subdir):
            raise VxAceDoctorError(
                f"Save directory must not be a symlink or junction: {save_subdir}",
                code="symlink_not_allowed",
            )
        if save_subdir.is_dir():
            resolved_sub = save_subdir.resolve(strict=True)
            if not resolved_sub.is_relative_to(resolved_game_dir):
                raise VxAceDoctorError(
                    f"Save directory escapes game_dir: {save_subdir}",
                    code="path_escape",
                )
            search_dirs.append(resolved_sub)
    search_dirs.append(resolved_game_dir)

    if save_name is not None:
        clean = _validate_single_rvdata2_name(save_name, field="save_name")
        for directory in search_dirs:
            raw_cand = directory / clean
            if not os.path.lexists(raw_cand):
                continue
            if _is_link_or_junction(raw_cand):
                raise VxAceDoctorError(
                    f"Save file must not be a symlink or junction: {clean!r}",
                    code="symlink_not_allowed",
                )
            st = raw_cand.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise VxAceDoctorError(
                    f"Save path is not a regular file: {clean!r}",
                    code="invalid_path",
                )
            resolved_cand = raw_cand.resolve(strict=True)
            if resolved_cand.parent != directory or not resolved_cand.is_relative_to(resolved_game_dir):
                raise VxAceDoctorError(
                    f"Save file escapes game_dir: {clean!r}",
                    code="path_escape",
                )
            return resolved_cand
        raise VxAceDoctorError(f"Save file not found: {clean}", code="file_not_found")

    candidates: list[tuple[int, str, Path]] = []
    seen: set[Path] = set()
    for directory in search_dirs:
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if _is_link_or_junction(entry):
                continue
            low = entry.name.lower()
            if not low.endswith(".rvdata2") or low in _VXACE_DB_EXCLUSIONS:
                continue
            if not (low.startswith("save") or low.startswith("autosave")):
                continue
            try:
                st = entry.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            try:
                resolved_entry = entry.resolve(strict=True)
            except OSError:
                continue
            if (
                resolved_entry in seen
                or resolved_entry.parent != directory
                or not resolved_entry.is_relative_to(resolved_game_dir)
            ):
                continue
            seen.add(resolved_entry)
            candidates.append((st.st_mtime_ns, low, resolved_entry))

    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _read_safe_rvdata2_bytes(path: Path, *, max_bytes: int, label: str) -> bytes:
    if _is_link_or_junction(path):
        raise VxAceDoctorError(
            f"{label} must not be a symlink or junction: {path.name}",
            code="symlink_not_allowed",
        )
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise VxAceDoctorError(f"{label} is not a regular file: {path.name}", code="invalid_path")
    if st.st_size > max_bytes:
        raise VxAceDoctorError(
            f"{label} exceeds max allowed size ({max_bytes} bytes): {st.st_size}",
            code="file_too_large",
        )
    return path.read_bytes()


def _inspect_runtime_map_events_from_save(
    gmap_obj: Any,
    sr: MarshalReader,
) -> dict[int, dict[str, Any]]:
    """从存档内 `Game_Map.@events` 提取运行态事件（`@erased`、`@trigger`、`@character_name`）。"""
    if not (isinstance(gmap_obj, tuple) and gmap_obj and gmap_obj[0] == "OBJ"):
        return {}
    ev_hash = _strip_wrappers(gmap_obj[2].get("@events"), sr)
    if not (isinstance(ev_hash, tuple) and ev_hash and ev_hash[0] == "HASH"):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for k, v in ev_hash[1]:
        eid = unwrap_int(k, sr)
        obj = resolve_link(v, sr)
        if not (isinstance(obj, tuple) and obj and obj[0] == "OBJ"):
            continue
        ivars = obj[2]
        if eid is None:
            eid = unwrap_int(ivars.get("@id"), sr)
        if eid is None:
            continue
        erased = bool(unwrap_bool(ivars.get("@erased"), sr))
        trigger = unwrap_int(ivars.get("@trigger"), sr)
        char_name = unwrap_str(ivars.get("@character_name"), sr)[0] or ""
        out[eid] = {
            "erased": erased,
            "trigger": trigger,
            "character_name": char_name,
        }
    return out


def _page_switch_conditions_allow(
    page_ivars: Mapping[str, Any],
    sr: MarshalReader,
    switches_state: Mapping[int, bool],
) -> bool:
    """保守判断静态事件页的开关条件是否未被存档明确关闭（无条件时返回 True）。"""
    cond = resolve_link(page_ivars.get("@condition"), sr)
    if not (isinstance(cond, tuple) and cond and cond[0] == "OBJ"):
        return True
    civars = cond[2]
    if unwrap_bool(civars.get("@switch1_valid"), sr) is True:
        sw1 = unwrap_int(civars.get("@switch1_id"), sr)
        if sw1 is not None and sw1 > 0 and not switches_state.get(sw1, False):
            return False
    if unwrap_bool(civars.get("@switch2_valid"), sr) is True:
        sw2 = unwrap_int(civars.get("@switch2_id"), sr)
        if sw2 is not None and sw2 > 0 and not switches_state.get(sw2, False):
            return False
    return True


def _inspect_static_map_and_tileset(
    resolved_game_dir: Path,
    map_id: int,
    *,
    runtime_events: Mapping[int, Mapping[str, Any]],
    switches_state: Mapping[int, bool],
) -> dict[str, Any]:
    """只读分析当前地图 `MapXXX.rvdata2` 与可选 `Tilesets.rvdata2`（优雅降级，上限保护）。"""
    data_dir = resolved_game_dir / "Data"
    if not os.path.lexists(data_dir):
        return {"available": False, "reason": "data_dir_missing"}
    if _is_link_or_junction(data_dir):
        raise VxAceDoctorError(
            f"Data directory must not be a symlink or junction: {data_dir}",
            code="symlink_not_allowed",
        )
    resolved_data_dir = data_dir.resolve(strict=True)
    if resolved_data_dir.parent != resolved_game_dir or not resolved_data_dir.is_dir():
        return {"available": False, "reason": "invalid_data_dir"}

    try:
        map_path, map_label, _ = _resolve_safe_map_file(resolved_game_dir, resolved_data_dir, map_id)
    except FileNotFoundError:
        return {"available": False, "reason": "map_file_not_found"}
    except ValueError as exc:
        msg = str(exc).lower()
        if "symlink" in msg or "junction" in msg:
            raise VxAceDoctorError(str(exc), code="symlink_not_allowed") from None
        return {"available": False, "reason": f"map_path_invalid: {exc}"}

    try:
        raw_map = _read_safe_rvdata2_bytes(map_path, max_bytes=_MAX_DATA_FILE_BYTES, label=map_label)
        chunks = parse_all_chunks(raw_map)
        map_obj = _strip_wrappers(chunks[0][1], chunks[0][2])
        sr = chunks[0][2]
    except VxAceDoctorError:
        raise
    except (MarshalError, OSError, ValueError) as exc:
        return {"available": False, "reason": f"map_parse_failed: {exc}"}

    if not (isinstance(map_obj, tuple) and map_obj and map_obj[0] == "OBJ"):
        return {"available": False, "reason": "map_root_not_object"}

    ivars = map_obj[2]
    width = unwrap_int(ivars.get("@width"), sr)
    height = unwrap_int(ivars.get("@height"), sr)
    tileset_id = unwrap_int(ivars.get("@tileset_id"), sr)
    display_name = unwrap_str(ivars.get("@display_name"), sr)[0] or ""

    # 可选解析 Tilesets.rvdata2
    tileset_name = ""
    tileset_available = False
    if tileset_id is not None and tileset_id > 0:
        raw_ts = resolved_data_dir / "Tilesets.rvdata2"
        if os.path.lexists(raw_ts):
            if _is_link_or_junction(raw_ts):
                raise VxAceDoctorError(
                    "Data/Tilesets.rvdata2 must not be a symlink or junction",
                    code="symlink_not_allowed",
                )
            try:
                ts_bytes = _read_safe_rvdata2_bytes(
                    raw_ts.resolve(strict=True),
                    max_bytes=_MAX_DATA_FILE_BYTES,
                    label="Tilesets.rvdata2",
                )
                ts_chunks = parse_all_chunks(ts_bytes)
                ts_arr = _strip_wrappers(ts_chunks[0][1], ts_chunks[0][2])
                ts_sr = ts_chunks[0][2]
                if isinstance(ts_arr, tuple) and ts_arr and ts_arr[0] == "ARRAY":
                    if 0 <= tileset_id < len(ts_arr[1]):
                        ts_obj = resolve_link(ts_arr[1][tileset_id], ts_sr)
                        if isinstance(ts_obj, tuple) and ts_obj and ts_obj[0] == "OBJ":
                            tileset_name = unwrap_str(ts_obj[2].get("@name"), ts_sr)[0] or ""
                            tileset_available = True
            except VxAceDoctorError:
                raise
            except (MarshalError, OSError, ValueError):
                pass

    # 解析地图事件：统计活跃事件、并行事件（trigger==4）与不同 character_name 位图种类数
    events_hash = _strip_wrappers(ivars.get("@events"), sr)
    total_events = 0
    active_events = 0
    parallel_event_ids: list[int] = []
    char_names: set[str] = set()

    if isinstance(events_hash, tuple) and events_hash and events_hash[0] == "HASH":
        for k, v in events_hash[1]:
            ev_obj = resolve_link(v, sr)
            if is_nil_node(ev_obj) or not (isinstance(ev_obj, tuple) and ev_obj[0] == "OBJ"):
                continue
            ev_ivars = ev_obj[2]
            eid = unwrap_int(ev_ivars.get("@id"), sr)
            if eid is None:
                eid = unwrap_int(k, sr)
            if eid is None:
                continue
            total_events += 1

            rt = runtime_events.get(eid)
            is_erased = bool(rt["erased"]) if rt is not None else False
            if not is_erased:
                active_events += 1

            if rt is not None and rt.get("character_name"):
                char_names.add(str(rt["character_name"]))

            pages_node = _strip_wrappers(ev_ivars.get("@pages"), sr)
            pages_items = (
                pages_node[1]
                if (isinstance(pages_node, tuple) and pages_node and pages_node[0] == "ARRAY")
                else []
            )

            static_parallel = False
            for raw_page in pages_items:
                p_obj = resolve_link(raw_page, sr)
                if not (isinstance(p_obj, tuple) and p_obj and p_obj[0] == "OBJ"):
                    continue
                p_ivars = p_obj[2]
                graphic = resolve_link(p_ivars.get("@graphic"), sr)
                if isinstance(graphic, tuple) and graphic and graphic[0] == "OBJ":
                    cname = unwrap_str(graphic[2].get("@character_name"), sr)[0] or ""
                    if cname:
                        char_names.add(cname)

                p_trig = unwrap_int(p_ivars.get("@trigger"), sr)
                if p_trig == 4 and _page_switch_conditions_allow(p_ivars, sr, switches_state):
                    static_parallel = True

            if not is_erased:
                if rt is not None and rt.get("trigger") is not None:
                    if rt["trigger"] == 4:
                        parallel_event_ids.append(eid)
                elif static_parallel:
                    parallel_event_ids.append(eid)

    # 补充存档运行态中存在但未在静态列表出现的 character_name
    for rt in runtime_events.values():
        if not rt.get("erased") and rt.get("character_name"):
            char_names.add(str(rt["character_name"]))

    parallel_event_ids.sort()
    sorted_chars = sorted(char_names)
    return {
        "available": True,
        "map_file": map_label,
        "map_file_size": len(raw_map),
        "display_name": display_name,
        "width": width,
        "height": height,
        "area": (width * height) if (width is not None and height is not None) else None,
        "tileset_id": tileset_id,
        "tileset_name": tileset_name,
        "tileset_available": tileset_available,
        "total_events": total_events,
        "active_events": active_events,
        "parallel_events": len(parallel_event_ids),
        "parallel_event_ids": parallel_event_ids[:30],
        "unique_character_names": len(sorted_chars),
        "character_names_preview": sorted_chars[:20],
    }


def _inspect_common_events_parallel(
    resolved_game_dir: Path,
    switches_state: Mapping[int, bool],
) -> dict[str, Any]:
    """只读扫描可选 `Data/CommonEvents.rvdata2`，统计总并行公共事件与当前激活并行公共事件数。"""
    data_dir = resolved_game_dir / "Data"
    if not os.path.lexists(data_dir) or _is_link_or_junction(data_dir):
        return {
            "available": False,
            "total": 0,
            "parallel_total": 0,
            "active_parallel": 0,
            "active_parallel_ids": [],
            "active_parallel_preview": [],
        }
    resolved_data_dir = data_dir.resolve(strict=True)
    raw_ce = resolved_data_dir / "CommonEvents.rvdata2"
    if not os.path.lexists(raw_ce):
        return {
            "available": False,
            "total": 0,
            "parallel_total": 0,
            "active_parallel": 0,
            "active_parallel_ids": [],
            "active_parallel_preview": [],
        }
    if _is_link_or_junction(raw_ce):
        raise VxAceDoctorError(
            "Data/CommonEvents.rvdata2 must not be a symlink or junction",
            code="symlink_not_allowed",
        )
    resolved_ce = raw_ce.resolve(strict=True)
    if resolved_ce.parent != resolved_data_dir or not resolved_ce.is_relative_to(resolved_game_dir):
        raise VxAceDoctorError(
            "Data/CommonEvents.rvdata2 escapes game_dir",
            code="path_escape",
        )

    try:
        raw = _read_safe_rvdata2_bytes(
            resolved_ce,
            max_bytes=_MAX_COMMON_EVENTS_FILE_BYTES,
            label="CommonEvents.rvdata2",
        )
        chunks = parse_all_chunks(raw)
        arr = _strip_wrappers(chunks[0][1], chunks[0][2])
        sr = chunks[0][2]
    except VxAceDoctorError as exc:
        if exc.code == "file_too_large":
            ce_size = 0
            try:
                ce_size = resolved_ce.stat().st_size
            except OSError:
                pass
            return {
                "available": False,
                "skipped_reason": "large_file_fast_skip",
                "size_bytes": ce_size,
                "total": 0,
                "parallel_total": 0,
                "active_parallel": 0,
                "active_parallel_ids": [],
                "active_parallel_preview": [],
            }
        raise
    except (MarshalError, OSError, ValueError):
        return {
            "available": False,
            "total": 0,
            "parallel_total": 0,
            "active_parallel": 0,
            "active_parallel_ids": [],
            "active_parallel_preview": [],
        }

    if not (isinstance(arr, tuple) and arr and arr[0] == "ARRAY"):
        return {
            "available": False,
            "total": 0,
            "parallel_total": 0,
            "active_parallel": 0,
            "active_parallel_ids": [],
            "active_parallel_preview": [],
        }

    total = 0
    parallel_total = 0
    active_list: list[dict[str, Any]] = []
    for idx, elem in enumerate(arr[1]):
        ce_obj = resolve_link(elem, sr)
        if is_nil_node(ce_obj) or not (isinstance(ce_obj, tuple) and ce_obj[0] == "OBJ"):
            continue
        total += 1
        ivars = ce_obj[2]
        trigger = unwrap_int(ivars.get("@trigger"), sr)
        # RGSS3 RPG::CommonEvent.@trigger: 0=None, 1=Autorun, 2=Parallel
        if trigger != 2:
            continue
        parallel_total += 1
        switch_id = unwrap_int(ivars.get("@switch_id"), sr)
        is_active = (
            (switch_id is None or switch_id == 0)
            or (switch_id > 0 and switches_state.get(switch_id, False) is True)
        )
        if is_active:
            raw_id = unwrap_int(ivars.get("@id"), sr)
            eff_id = raw_id if (raw_id is not None and raw_id > 0) else idx
            name = unwrap_str(ivars.get("@name"), sr)[0] or ""
            active_list.append({"id": eff_id, "name": name, "switch_id": switch_id})

    return {
        "available": True,
        "total": total,
        "parallel_total": parallel_total,
        "active_parallel": len(active_list),
        "active_parallel_ids": [item["id"] for item in active_list[:30]],
        "active_parallel_preview": active_list[:10],
    }


def diagnose_save_and_map(game_dir: Path | str, *, save_name: str | None = None) -> dict[str, Any]:
    """只读解析最新（或指定）`.rvdata2` 存档与当前所在地图、图块集及并行公共事件指标。"""
    dir_info = _resolve_doctor_game_dir(game_dir)
    resolved_game_dir: Path = dir_info["resolved_game_dir"]

    save_path = _resolve_target_save_path(resolved_game_dir, save_name)
    if save_path is None:
        return {
            "has_save": False,
            "game_dir": str(resolved_game_dir),
            "save_name": None,
            "save_path": None,
            "save_size_bytes": 0,
            "save_size_mb": 0.0,
            "total_objects": 0,
            "total_symbols": 0,
            "total_ast_nodes": 0,
            "ast_walk_truncated": False,
            "top_bloat_keys": [],
            "map_id": None,
            "player": {"x": None, "y": None},
            "zoom_mode": False,
            "zoom_detail": {"enabled": False, "source": None, "value": None},
            "map": {"available": False, "reason": "no_save"},
            "common_events": {"available": False, "total": 0, "parallel_total": 0, "active_parallel": 0},
        }

    raw = _read_safe_rvdata2_bytes(save_path, max_bytes=_MAX_SAVE_FILE_BYTES, label=save_path.name)
    try:
        chunks = parse_all_chunks(raw)
    except MarshalError as exc:
        raise VxAceDoctorError(
            f"Failed to parse Marshal 4.8 save {save_path.name!r}: {exc}",
            code="invalid_marshal",
        ) from None

    # 定位 contents chunk
    best_chunk: tuple[int, Any, MarshalReader] | None = None
    best_score = 0
    for item in chunks:
        root_node, sr = item[1], item[2]
        unwrapped = _strip_wrappers(root_node, sr)
        if not (isinstance(unwrapped, tuple) and unwrapped and unwrapped[0] == "HASH"):
            continue
        names = {
            kname
            for k, _ in unwrapped[1]
            if (kname := _hash_key_name(k, sr)) is not None
        }
        score = len(names & _SAVE_CONTENT_MARKERS)
        if score > best_score:
            best_score = score
            best_chunk = (item[0], unwrapped, sr)

    if best_chunk is None:
        raise VxAceDoctorError(
            f"Could not locate VX Ace contents hash in {save_path.name!r}",
            code="invalid_marshal",
        )

    _, contents_hash, sr = best_chunk
    save_size_bytes = len(raw)
    total_objects = sum(len(c[2].objects) for c in chunks)
    total_symbols = sum(len(c[2].symbols) for c in chunks)

    # 统计顶层键节点规模与精确字节跨度
    bloat_rows: list[dict[str, Any]] = []
    total_ast_nodes = 0
    ast_truncated = False
    remaining_budget = _MAX_AST_NODES_WALK
    for k_node, v_node in contents_hash[1]:
        kname = _hash_key_name(k_node, sr) or "<unknown>"
        try:
            vs, ve = node_span(v_node)
            byte_span = max(0, ve - vs)
        except Exception:
            byte_span = 0
        if remaining_budget > 0:
            sub_nodes, sub_trunc = _count_ast_nodes(v_node, cap=remaining_budget)
            total_ast_nodes += sub_nodes
            remaining_budget = max(0, remaining_budget - sub_nodes)
            if sub_trunc:
                ast_truncated = True
        else:
            sub_nodes = 0
            ast_truncated = True
        bloat_rows.append(
            {
                "key": kname,
                "byte_span": byte_span,
                "byte_ratio": round(byte_span / save_size_bytes, 4) if save_size_bytes > 0 else 0.0,
                "node_count": sub_nodes,
                "type": _node_label(v_node, sr),
            }
        )
    bloat_rows.sort(key=lambda r: (r["byte_span"], r["node_count"]), reverse=True)

    gmap = resolve_link(_hash_lookup_key(contents_hash, "map", sr), sr)
    player = resolve_link(_hash_lookup_key(contents_hash, "player", sr), sr)
    self_sw = resolve_link(_hash_lookup_key(contents_hash, "self_switches", sr), sr)

    map_id = unwrap_int(gmap[2].get("@map_id"), sr) if (isinstance(gmap, tuple) and gmap and gmap[0] == "OBJ") else None
    player_x = unwrap_int(player[2].get("@x"), sr) if (isinstance(player, tuple) and player and player[0] == "OBJ") else None
    player_y = unwrap_int(player[2].get("@y"), sr) if (isinstance(player, tuple) and player and player[0] == "OBJ") else None

    self_switches_count = 0
    if isinstance(self_sw, tuple) and self_sw and self_sw[0] == "OBJ":
        ss_data = _strip_wrappers(self_sw[2].get("@data"), sr)
        if isinstance(ss_data, tuple) and ss_data and ss_data[0] == "HASH":
            self_switches_count = len(ss_data[1])

    switches_state = _extract_switches_dict(contents_hash, sr)
    switches_on_count = sum(1 for v in switches_state.values() if v)
    zoom_detail = _detect_zoom_mode(contents_hash, sr)
    runtime_events = _inspect_runtime_map_events_from_save(gmap, sr)

    if map_id is not None and 1 <= map_id <= 9999:
        map_diag = _inspect_static_map_and_tileset(
            resolved_game_dir,
            map_id,
            runtime_events=runtime_events,
            switches_state=switches_state,
        )
    else:
        map_diag = {"available": False, "reason": "invalid_or_missing_map_id"}

    # 当静态 MapXXX 不可用（例如未解包 .rgss3a）但存档内存在 Game_Map.@events 时，优雅回退运行态统计
    if not map_diag.get("available") and runtime_events:
        active_rt = [eid for eid, ev in runtime_events.items() if not ev["erased"]]
        parallel_rt = sorted(eid for eid, ev in runtime_events.items() if not ev["erased"] and ev["trigger"] == 4)
        rt_chars = sorted({ev["character_name"] for ev in runtime_events.values() if not ev["erased"] and ev["character_name"]})
        map_diag = {
            **map_diag,
            "runtime_fallback": True,
            "total_events": len(runtime_events),
            "active_events": len(active_rt),
            "parallel_events": len(parallel_rt),
            "parallel_event_ids": parallel_rt[:30],
            "unique_character_names": len(rt_chars),
            "character_names_preview": rt_chars[:20],
        }

    ce_diag = _inspect_common_events_parallel(resolved_game_dir, switches_state)

    return {
        "has_save": True,
        "game_dir": str(resolved_game_dir),
        "save_name": save_path.name,
        "save_path": str(save_path),
        "save_size_bytes": save_size_bytes,
        "save_size_mb": round(save_size_bytes / _MIB, 3),
        "total_objects": total_objects,
        "total_symbols": total_symbols,
        "total_ast_nodes": total_ast_nodes,
        "ast_walk_truncated": ast_truncated,
        "top_bloat_keys": bloat_rows[:_MAX_BLOAT_KEYS],
        "switches_on_count": switches_on_count,
        "self_switches_count": self_switches_count,
        "map_id": map_id,
        "player": {"x": player_x, "y": player_y},
        "zoom_mode": bool(zoom_detail["enabled"]),
        "zoom_detail": zoom_detail,
        "map": map_diag,
        "common_events": ce_diag,
        # 顶层快捷汇总指标，便于调用方与下波 UI 卡片直接读取
        "map_width": map_diag.get("width"),
        "map_height": map_diag.get("height"),
        "active_events": map_diag.get("active_events", 0),
        "parallel_events": map_diag.get("parallel_events", 0),
        "active_parallel_common_events": ce_diag.get("active_parallel", 0),
        "unique_character_names": map_diag.get("unique_character_names", 0),
    }


# ---------------------------------------------------------------------------
# 4. 活进程纯只读诊断（内存、GDI/USER 句柄、非系统注入 DLL）
# ---------------------------------------------------------------------------


def _default_windows_process_probe(
    *,
    pid: int | None = None,
    game_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """纯只读 Windows 系统命令探针（仅 PowerShell `Get-Process`，零 `ctypes`、零内存读）。"""
    del game_dir  # 进程过滤在 Python 层严格完成，避免拼接进命令行
    if os.name != "nt":
        return []

    env = dict(os.environ)
    if pid is not None:
        env["JIZAI_DOCTOR_PID"] = str(pid)
    else:
        env.pop("JIZAI_DOCTOR_PID", None)

    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _PS_LIVE_PROBE_SCRIPT,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=8.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    if proc.returncode != 0:
        return []
    raw_out = proc.stdout.strip()
    if not raw_out:
        return []
    try:
        parsed = json.loads(raw_out)
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def _classify_loaded_dlls(
    modules: Sequence[Any],
    *,
    game_dir_keys: set[str],
) -> list[dict[str, Any]]:
    """筛选并分类非 Windows 系统注入 DLL（识别 `RGSSHook.dll` / 杀软钩子 / 覆层等）。"""
    non_system: list[dict[str, Any]] = []
    seen: set[str] = set()

    for raw_mod in modules:
        if isinstance(raw_mod, Mapping):
            mod_path = str(raw_mod.get("path") or raw_mod.get("file") or raw_mod.get("name") or "").strip()
        elif isinstance(raw_mod, str):
            mod_path = raw_mod.strip()
        else:
            continue
        if not mod_path:
            continue
        base_name = ntpath.basename(mod_path)
        low_name = base_name.lower()
        if not low_name.endswith(".dll"):
            continue

        norm_path = mod_path.replace("/", "\\").lower()
        dedup_key = norm_path
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        # 排除 Windows 系统目录 DLL
        if any(marker in norm_path for marker in _SYSTEM_DLL_DIR_MARKERS):
            continue

        # 判断是否位于游戏目录内
        in_game_dir = False
        if "\\" in norm_path and game_dir_keys:
            mod_dir_key = _norm_path_key(ntpath.dirname(mod_path))
            for gkey in game_dir_keys:
                if mod_dir_key == gkey or mod_dir_key.startswith(gkey + os.sep):
                    in_game_dir = True
                    break

        # 跳过游戏自带标准 RGSS 运行库 DLL
        if low_name in _RGSS_RUNTIME_DLLS:
            continue

        category = "third_party_unknown"
        risk_zh = "外部非系统模块注入"
        if any(kw in low_name or kw in norm_path for kw in _RGSS_HOOK_KEYWORDS):
            category = "rgss_hook"
            risk_zh = "RGSS 钩子/翻译或修改器注入模块"
        elif any(kw in low_name or kw in norm_path for kw in _AV_HOOK_KEYWORDS):
            category = "antivirus_hook"
            risk_zh = "安全软件/杀毒防护注入钩子"
        elif any(kw in low_name or kw in norm_path for kw in _OVERLAY_DLL_KEYWORDS):
            category = "overlay"
            risk_zh = "游戏覆层/录屏/性能监控注入钩子"
        elif in_game_dir:
            category = "game_local_dll"
            risk_zh = "游戏目录自带第三方扩展 DLL"

        non_system.append(
            {
                "name": base_name,
                "path": mod_path,
                "category": category,
                "in_game_dir": in_game_dir,
                "risk_zh": risk_zh,
            }
        )

    cat_order = {
        "rgss_hook": 0,
        "antivirus_hook": 1,
        "overlay": 2,
        "third_party_unknown": 3,
        "game_local_dll": 4,
    }
    non_system.sort(key=lambda item: (cat_order.get(item["category"], 9), item["name"].lower()))
    return non_system


def _safe_optional_int(val: Any) -> int | None:
    if _is_int_strict(val) and val >= 0:
        return val
    return None


def _select_matching_process(
    raw_result: Any,
    *,
    pid: int | None,
    game_dir_keys: set[str],
) -> Mapping[str, Any] | None:
    if raw_result is None:
        return None
    if isinstance(raw_result, Mapping):
        if raw_result.get("running") is False:
            return None
        candidates: list[Mapping[str, Any]] = [raw_result]
    elif isinstance(raw_result, Sequence) and not isinstance(raw_result, (str, bytes, bytearray)):
        candidates = [item for item in raw_result if isinstance(item, Mapping) and item.get("running") is not False]
    else:
        return None

    if not candidates:
        return None

    if pid is not None:
        for cand in candidates:
            if cand.get("pid") == pid:
                return cand
        return None

    if game_dir_keys:
        matched: list[Mapping[str, Any]] = []
        for cand in candidates:
            exe_path = str(cand.get("exe_path") or "").strip()
            if not exe_path or _is_unc_or_device_path(exe_path):
                continue
            exe_dir_key = _norm_path_key(ntpath.dirname(exe_path))
            if exe_dir_key in game_dir_keys:
                matched.append(cand)
                continue
            # 兼容 MTool 联接包装进程 exe_path
            ro = resolve_readonly_game_dir(exe_path)
            if ro is not None and _norm_path_key(ro["resolved_game_dir"]) in game_dir_keys:
                matched.append(cand)
        if matched:
            matched.sort(key=lambda item: int(item.get("pid") or 0))
            return matched[0]
        # 若调用方仅传单条无 exe_path 的 mock dict，仍允许通过；若带 exe_path 且明确属于其他目录则不误配
        if len(candidates) == 1 and not str(candidates[0].get("exe_path") or "").strip():
            return candidates[0]
        return None

    candidates.sort(key=lambda item: int(item.get("pid") or 0))
    return candidates[0]


def diagnose_live_process(
    *,
    pid: int | None = None,
    game_dir: Path | str | None = None,
    process_probe: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """只读诊断运行中的 VX Ace 进程内存、GDI/USER 句柄与非系统注入 DLL（严禁 `ctypes` 读内存）。"""
    if pid is not None:
        if not _is_int_strict(pid) or not (0 < pid <= 0xFFFFFFFF):
            raise VxAceDoctorError(
                f"pid must be a positive 32-bit int (not bool), got {pid!r}",
                code="invalid_argument",
            )
    if process_probe is not None and not callable(process_probe):
        raise VxAceDoctorError(
            f"process_probe must be callable or None, got {type(process_probe).__name__}",
            code="invalid_argument",
        )

    resolved_game_dir: Path | None = None
    game_dir_keys: set[str] = set()
    if game_dir is not None:
        dir_info = _resolve_doctor_game_dir(game_dir)
        resolved_game_dir = dir_info["resolved_game_dir"]
        game_dir_keys.add(_norm_path_key(str(resolved_game_dir)))
        game_dir_keys.add(_norm_path_key(str(dir_info["input_dir"])))

    probe_fn = process_probe if process_probe is not None else _default_windows_process_probe
    try:
        raw_probe = probe_fn(pid=pid, game_dir=resolved_game_dir)
    except VxAceDoctorError:
        raise
    except Exception as exc:
        raise VxAceDoctorError(f"process_probe failed: {exc}", code="process_probe_error") from None

    proc = _select_matching_process(raw_probe, pid=pid, game_dir_keys=game_dir_keys)
    if proc is None:
        return {"running": False}

    proc_pid = _safe_optional_int(proc.get("pid"))
    if proc_pid is None or proc_pid <= 0:
        return {"running": False}

    name = str(proc.get("name") or "Game.exe")
    exe_path_raw = proc.get("exe_path")
    exe_path = str(exe_path_raw).strip() if isinstance(exe_path_raw, str) and exe_path_raw.strip() else None

    if exe_path and not game_dir_keys and not _is_unc_or_device_path(exe_path):
        exe_parent = ntpath.dirname(exe_path)
        if exe_parent:
            game_dir_keys.add(_norm_path_key(exe_parent))

    private_bytes = _safe_optional_int(proc.get("private_bytes"))
    virtual_bytes = _safe_optional_int(proc.get("virtual_bytes"))
    working_set_bytes = _safe_optional_int(proc.get("working_set_bytes"))
    gdi_handles = _safe_optional_int(proc.get("gdi_handles"))
    user_handles = _safe_optional_int(proc.get("user_handles"))
    handle_count = _safe_optional_int(proc.get("handle_count"))

    # 判定 32 位地址空间上限（2GB vs 4GB LAA）
    laa_enabled: bool | None = proc.get("laa_enabled") if _is_bool_strict(proc.get("laa_enabled")) else None
    if laa_enabled is None and exe_path and not _is_unc_or_device_path(exe_path):
        try:
            if os.path.lexists(exe_path) and not _is_link_or_junction(Path(exe_path)):
                pe_info = inspect_pe_laa(exe_path)
                laa_enabled = bool(pe_info["laa_enabled"])
        except (VxAceDoctorError, OSError):
            pass

    va_limit_bytes = (4 * _GIB) if laa_enabled is True else (2 * _GIB)
    peak_mem_bytes = max(v for v in (virtual_bytes, private_bytes) if v is not None) if (
        virtual_bytes is not None or private_bytes is not None
    ) else None
    memory_pressure_ratio = round(peak_mem_bytes / va_limit_bytes, 4) if peak_mem_bytes is not None else None

    raw_modules = proc.get("modules")
    if raw_modules is None:
        raw_modules = proc.get("loaded_dlls")
    modules_seq = raw_modules if isinstance(raw_modules, Sequence) and not isinstance(raw_modules, (str, bytes)) else ()
    non_system_dlls = _classify_loaded_dlls(modules_seq, game_dir_keys=game_dir_keys)

    alerts: list[str] = []
    if memory_pressure_ratio is not None:
        if memory_pressure_ratio >= _MEM_CRIT_RATIO:
            alerts.append("memory_critical")
        elif memory_pressure_ratio >= _MEM_WARN_RATIO:
            alerts.append("memory_warn")
    if gdi_handles is not None and gdi_handles > _GDI_WARN_HANDLES:
        alerts.append("gdi_critical" if gdi_handles > _GDI_CRIT_HANDLES else "gdi_warn")
    if user_handles is not None and user_handles > _USER_WARN_HANDLES:
        alerts.append("user_handles_critical" if user_handles > _USER_CRIT_HANDLES else "user_handles_warn")
    if any(d["category"] in ("rgss_hook", "antivirus_hook", "overlay") for d in non_system_dlls):
        alerts.append("injected_dll_detected")

    return {
        "running": True,
        "pid": proc_pid,
        "name": name,
        "exe_path": exe_path,
        "laa_enabled": laa_enabled,
        "va_limit_gb": 4 if laa_enabled is True else 2,
        "private_bytes": private_bytes,
        "private_mb": round(private_bytes / _MIB, 2) if private_bytes is not None else None,
        "virtual_bytes": virtual_bytes,
        "virtual_mb": round(virtual_bytes / _MIB, 2) if virtual_bytes is not None else None,
        "working_set_bytes": working_set_bytes,
        "working_set_mb": round(working_set_bytes / _MIB, 2) if working_set_bytes is not None else None,
        "memory_pressure_ratio": memory_pressure_ratio,
        "gdi_handles": gdi_handles,
        "user_handles": user_handles,
        "handle_count": handle_count,
        "total_modules_count": len(modules_seq),
        "non_system_dlls": non_system_dlls,
        "alerts": alerts,
    }


# ---------------------------------------------------------------------------
# 5. 综合体检报告编排
# ---------------------------------------------------------------------------


def _find_game_exe(dir_info: Mapping[str, Any]) -> Path | None:
    """在安全游戏根目录查找 `Game.exe`（若无则尝试查找首个非软链 `.exe`）。"""
    resolved_game_dir: Path = dir_info["resolved_game_dir"]
    input_dir: Path = dir_info["input_dir"]

    roots: list[Path] = [resolved_game_dir]
    if dir_info["via_symlink_wrapper"] and input_dir != resolved_game_dir and not _is_link_or_junction(input_dir):
        roots.append(input_dir)

    for root in roots:
        direct = root / "Game.exe"
        if os.path.lexists(direct):
            return direct
    for root in roots:
        try:
            exes = sorted(
                (p for p in root.iterdir() if p.name.lower().endswith(".exe")),
                key=lambda p: p.name.lower(),
            )
        except OSError:
            continue
        for exe in exes:
            if not _is_link_or_junction(exe):
                return exe
    return None


def _append_finding(
    findings: list[dict[str, str]],
    *,
    severity: str,
    code: str,
    title: str,
    detail: str,
    suggestion: str,
) -> None:
    findings.append(
        {
            "severity": severity,
            "code": code,
            "title": title,
            "detail": detail,
            "suggestion": suggestion,
        }
    )


def run_vxace_doctor(
    game_dir: Path | str,
    *,
    save_name: str | None = None,
    include_live: bool = True,
    process_probe: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """执行 VX Ace 四维只读运行体检（LAA / 存档与地图 / errors.txt / 活进程），输出分级报告。"""
    if not _is_bool_strict(include_live):
        raise VxAceDoctorError(
            f"include_live must be a bool, got {type(include_live).__name__}",
            code="invalid_argument",
        )

    dir_info = _resolve_doctor_game_dir(game_dir)
    resolved_game_dir: Path = dir_info["resolved_game_dir"]
    findings: list[dict[str, str]] = []

    # 1. PE LAA 检查
    exe_cand = _find_game_exe(dir_info)
    if exe_cand is None:
        laa: dict[str, Any] = {
            "found": False,
            "valid_pe": False,
            "path": None,
            "laa_enabled": None,
            "needs_laa_patch": False,
        }
    else:
        try:
            laa = inspect_pe_laa(exe_cand)
        except VxAceDoctorError as exc:
            if exc.code in ("unsafe_path", "symlink_not_allowed", "path_escape"):
                raise
            laa = {
                "found": True,
                "valid_pe": False,
                "path": str(exe_cand),
                "laa_enabled": None,
                "needs_laa_patch": False,
                "error": str(exc),
                "error_code": exc.code,
            }
            _append_finding(
                findings,
                severity="warn",
                code="invalid_game_exe_pe",
                title="Game.exe PE 头解析异常",
                detail=f"无法将 {exe_cand.name} 解析为标准 PE 可执行文件：{exc}",
                suggestion="确认游戏主程序是否完整、未被加壳破坏或误指向非可执行文件。",
            )

    if laa.get("needs_laa_patch"):
        _append_finding(
            findings,
            severity="warn",
            code="pe_laa_disabled",
            title="32 位主程序未开启 4GB LAA",
            detail=(
                f"{Path(laa['path']).name} 为 32 位 PE（Characteristics={laa['characteristics_hex']}），"
                "未设置 IMAGE_FILE_LARGE_ADDRESS_AWARE（0x0020），虚拟地址空间被限制在 2GB。"
            ),
            suggestion="大型 Mod/高密地图极易触碰 2GB 上限闪退，建议备份原文件后对主程序开启 4GB LAA 标志。",
        )

    # 2. 存档与地图/公共事件诊断
    save_map = diagnose_save_and_map(game_dir, save_name=save_name)
    if save_map.get("has_save"):
        save_bytes = save_map["save_size_bytes"]
        save_mb = save_map["save_size_mb"]
        if save_bytes >= _SAVE_CRIT_BYTES:
            _append_finding(
                findings,
                severity="critical",
                code="save_size_critical",
                title="存档体积严重膨胀",
                detail=f"存档 {save_map['save_name']} 体积已达 {save_mb} MiB（>= 32 MiB），读档与 GC 崩溃风险极高。",
                suggestion="查看 top_bloat_keys 定位膨胀来源，先用自动备份留底并清理异常缓存对象/多余历史数据。",
            )
        elif save_bytes >= _SAVE_WARN_BYTES:
            _append_finding(
                findings,
                severity="warn",
                code="save_size_warn",
                title="存档体积偏大",
                detail=f"存档 {save_map['save_name']} 体积为 {save_mb} MiB（>= 10 MiB），读档耗时与内存峰值会明显上升。",
                suggestion="关注 top_bloat_keys 占比最高的顶层对象，避免插件持续往存档追加无界缓存。",
            )

        if (
            save_map["total_objects"] >= _SAVE_WARN_OBJECTS
            or save_map["total_ast_nodes"] >= _SAVE_WARN_AST_NODES
        ):
            _append_finding(
                findings,
                severity="warn",
                code="save_object_graph_bloated",
                title="存档对象图规模过大",
                detail=(
                    f"存档含 {save_map['total_objects']} 个 Marshal 对象、"
                    f"{save_map['total_ast_nodes']} 个 AST 节点，RGSS3 读档与 Ruby GC 停顿将显著增大。"
                ),
                suggestion="检查 top_bloat_keys 中的超大容器（如 actors/map/party），排查脚本重复生成对象。",
            )

        top_keys = save_map.get("top_bloat_keys") or []
        if top_keys and save_bytes >= _BLOAT_KEY_MIN_SAVE_BYTES:
            top0 = top_keys[0]
            if top0["byte_ratio"] >= _BLOAT_KEY_RATIO_WARN:
                _append_finding(
                    findings,
                    severity="warn",
                    code="save_top_key_bloat",
                    title=f"存档顶层键 '{top0['key']}' 占比异常集中",
                    detail=(
                        f"键 '{top0['key']}'（{top0['type']}）占存档字节 {top0['byte_ratio'] * 100:.1f}%"
                        f"（{top0['byte_span'] / _MIB:.2f} MiB，{top0['node_count']} 节点）。"
                    ),
                    suggestion=f"重点排查写入 '{top0['key']}' 的脚本或 Mod（如立绘缓存、事件记录或冗余道具表）。",
                )

        uniq_chars = save_map.get("unique_character_names", 0)
        if uniq_chars > _UNIQUE_CHAR_CRIT:
            _append_finding(
                findings,
                severity="critical",
                code="map_character_bitmap_critical",
                title="当前地图行走图种类极高（严重缓存震荡风险）",
                detail=(
                    f"地图 #{save_map['map_id']} 涉及 {uniq_chars} 种不同 character_name 位图（> 150），"
                    "极易引发 RGSS3 位图缓存抖动、掉帧或 GDI/显存耗尽闪退。"
                ),
                suggestion="尽量开启 4GB LAA，离开该高密地图后再频繁存档，并排查未释放位图的图像插件。",
            )
        elif uniq_chars > _UNIQUE_CHAR_WARN:
            _append_finding(
                findings,
                severity="warn",
                code="map_character_bitmap_warn",
                title="当前地图行走图种类偏高（缓存震荡预警）",
                detail=(
                    f"地图 #{save_map['map_id']} 涉及 {uniq_chars} 种不同 character_name 位图（> 80），"
                    "高密渲染场景易造成位图缓存频繁换入换出与卡顿。"
                ),
                suggestion="建议开启 4GB LAA 并关闭不必要的地图缩放或滤镜覆层以降低位图驻留压力。",
            )

        active_ev = save_map.get("active_events", 0)
        if active_ev >= _ACTIVE_EVENTS_CRIT:
            _append_finding(
                findings,
                severity="critical",
                code="map_active_events_critical",
                title="当前地图活跃事件数过高",
                detail=f"地图 #{save_map['map_id']} 活跃事件数达 {active_ev} 个（>= 300），每帧遍历更新负担极重。",
                suggestion="在高密区域避免叠加加速插件或高倍缩放，必要时排查冗余未清理事件。",
            )
        elif active_ev >= _ACTIVE_EVENTS_WARN:
            _append_finding(
                findings,
                severity="warn",
                code="map_active_events_warn",
                title="当前地图活跃事件数偏多",
                detail=f"地图 #{save_map['map_id']} 活跃事件数为 {active_ev} 个（>= 150），可能导致帧率波动。",
                suggestion="关注同图并行事件与行走图加载量，减少后台覆层与杀毒扫描干扰。",
            )

        parallel_ev = save_map.get("parallel_events", 0)
        if parallel_ev >= _PARALLEL_EVENTS_CRIT:
            _append_finding(
                findings,
                severity="critical",
                code="map_parallel_events_critical",
                title="当前地图并行事件数过多",
                detail=f"地图 #{save_map['map_id']} 有 {parallel_ev} 个并行事件（trigger == 4，>= 30），每帧多 Fiber 并发轮询极易卡死或诱发 FiberError。",
                suggestion="排查是否有未加等待（Wait）或未关闭开关的并行事件空转。",
            )
        elif parallel_ev >= _PARALLEL_EVENTS_WARN:
            _append_finding(
                findings,
                severity="warn",
                code="map_parallel_events_warn",
                title="当前地图并行事件数偏多",
                detail=f"地图 #{save_map['map_id']} 有 {parallel_ev} 个并行事件（trigger == 4，>= 15），会持续占用每帧脚本预算。",
                suggestion="若出现周期性掉帧，优先排查这些并行事件（parallel_event_ids）的执行频率。",
            )

        active_pce = save_map.get("active_parallel_common_events", 0)
        if active_pce >= _ACTIVE_PARALLEL_CE_CRIT:
            _append_finding(
                findings,
                severity="critical",
                code="parallel_common_events_critical",
                title="激活的并行公共事件数过多",
                detail=f"当前存档同时激活了 {active_pce} 个并行公共事件（>= 15），全局每帧都会持续执行。",
                suggestion="结合 active_parallel_preview 检查是否存在任务结束后未关闭的公共事件触发开关。",
            )
        elif active_pce >= _ACTIVE_PARALLEL_CE_WARN:
            _append_finding(
                findings,
                severity="warn",
                code="parallel_common_events_warn",
                title="激活的并行公共事件数偏多",
                detail=f"当前存档同时激活了 {active_pce} 个并行公共事件（>= 8），会抬高全局 CPU 占用。",
                suggestion="核对 active_parallel_preview 中各公共事件的触发开关是否均需常驻开启。",
            )

        if save_map.get("zoom_mode"):
            zsrc = save_map["zoom_detail"].get("source")
            zval = save_map["zoom_detail"].get("value")
            _append_finding(
                findings,
                severity="warn",
                code="map_zoom_mode_enabled",
                title="检测到地图缩放模式已开启",
                detail=f"存档显示地图缩放处于开启状态（{zsrc}={zval!r}），会显著放大视口重绘与位图缓存压力。",
                suggestion="若在高密地图频繁掉帧或崩溃，建议先关闭地图缩放模式测试稳定性。",
            )

    # 3. errors.txt 解析
    errors_log = parse_errors_log(game_dir)
    if errors_log.get("exists") and errors_log.get("latest"):
        latest_err = errors_log["latest"]
        cause = latest_err["cause_code"]
        sev = (
            "critical"
            if cause in ("memory_or_bitmap_exhausted", "stack_overflow", "corrupt_marshal_or_stream")
            else "warn"
        )
        exc_label = latest_err.get("exception_class") or "运行时异常"
        loc_part = f"（{latest_err['script_location']}）" if latest_err.get("script_location") else ""
        _append_finding(
            findings,
            severity=sev,
            code=f"errors_log_{cause}",
            title=f"errors.txt 存在近期报错：{exc_label}",
            detail=f"{loc_part}{latest_err.get('diagnosis_zh', '')} 原始信息：{latest_err.get('message', '')}".strip(),
            suggestion=latest_err.get("suggestion_zh", "结合 errors.txt 堆栈排查对应脚本。"),
        )

    # 4. 活进程诊断
    if include_live:
        live = diagnose_live_process(game_dir=game_dir, process_probe=process_probe)
        # 若活进程本身未解析出 LAA，复用步骤 1 的 PE 检查结果校准内存压力比与 alerts
        if live.get("running") and live.get("laa_enabled") is None and _is_bool_strict(laa.get("laa_enabled")):
            live_laa = bool(laa["laa_enabled"])
            live["laa_enabled"] = live_laa
            live["va_limit_gb"] = 4 if live_laa else 2
            peak = max(
                (v for v in (live.get("virtual_bytes"), live.get("private_bytes")) if v is not None),
                default=None,
            )
            if peak is not None:
                ratio_recalc = round(peak / (live["va_limit_gb"] * _GIB), 4)
                live["memory_pressure_ratio"] = ratio_recalc
                base_alerts = [a for a in live.get("alerts", []) if a not in ("memory_warn", "memory_critical")]
                if ratio_recalc >= _MEM_CRIT_RATIO:
                    base_alerts.insert(0, "memory_critical")
                elif ratio_recalc >= _MEM_WARN_RATIO:
                    base_alerts.insert(0, "memory_warn")
                live["alerts"] = base_alerts
    else:
        live = {"running": False, "skipped": True}

    if live.get("running"):
        ratio = live.get("memory_pressure_ratio")
        va_gb = live.get("va_limit_gb", 2)
        if ratio is not None:
            if ratio >= _MEM_CRIT_RATIO:
                _append_finding(
                    findings,
                    severity="critical",
                    code="live_memory_critical",
                    title=f"活进程内存逼近 {va_gb}GB 硬上限",
                    detail=(
                        f"进程 PID={live['pid']} 当前虚拟内存 {live.get('virtual_mb')} MiB / "
                        f"私有内存 {live.get('private_mb')} MiB，已占 {va_gb}GB 上限的 {ratio * 100:.1f}%，随时可能 OOM 闪退。"
                    ),
                    suggestion="立即保存进度并重启游戏释放碎片内存；若尚未开启 4GB LAA 请尽快打补丁。",
                )
            elif ratio >= _MEM_WARN_RATIO:
                _append_finding(
                    findings,
                    severity="warn",
                    code="live_memory_warn",
                    title=f"活进程内存占用偏高（逼近 {va_gb}GB 上限）",
                    detail=(
                        f"进程 PID={live['pid']} 当前虚拟内存 {live.get('virtual_mb')} MiB / "
                        f"私有内存 {live.get('private_mb')} MiB，已达 {va_gb}GB 上限的 {ratio * 100:.1f}%。"
                    ),
                    suggestion="建议尽快存档并适时重启游戏，同时检查是否已开启 4GB LAA。",
                )

        gdi = live.get("gdi_handles")
        if gdi is not None and gdi > _GDI_WARN_HANDLES:
            sev = "critical" if gdi > _GDI_CRIT_HANDLES else "warn"
            _append_finding(
                findings,
                severity=sev,
                code="live_gdi_handles_leak",
                title="活进程 GDI 句柄偏高（疑似位图泄漏）",
                detail=f"进程 PID={live['pid']} 当前 GDI 句柄数为 {gdi}（Windows 单进程默认硬上限 10,000）。",
                suggestion="尽快保存并重启游戏；超过 10,000 将直接触发 `RGSSError: failed to create bitmap` 闪退。",
            )

        user_h = live.get("user_handles")
        if user_h is not None and user_h > _USER_WARN_HANDLES:
            sev = "critical" if user_h > _USER_CRIT_HANDLES else "warn"
            _append_finding(
                findings,
                severity=sev,
                code="live_user_handles_leak",
                title="活进程 USER 句柄偏高（疑似窗口/控件句柄泄漏）",
                detail=f"进程 PID={live['pid']} 当前 USER 句柄数为 {user_h}（Windows 单进程默认硬上限 10,000）。",
                suggestion="尽快保存并重启游戏，排查不断创建未销毁窗口/钩子的外部插件或覆层。",
            )

        non_sys = live.get("non_system_dlls") or []
        risky_dlls = [d for d in non_sys if d["category"] in ("rgss_hook", "antivirus_hook", "overlay")]
        if risky_dlls:
            preview = ", ".join(f"{d['name']}({d['category']})" for d in risky_dlls[:6])
            _append_finding(
                findings,
                severity="warn",
                code="live_injected_dlls",
                title=f"检测到 {len(risky_dlls)} 个非系统注入 DLL",
                detail=f"进程 PID={live['pid']} 已加载非系统钩子/覆层模块：{preview}。",
                suggestion="若游戏出现莫名闪退、输入卡顿或画面黑屏，建议将游戏目录加入杀软白名单并关闭录屏/覆层软件测试。",
            )

    findings.sort(key=lambda item: (_SEVERITY_ORDER.get(item["severity"], 9), item["code"]))
    crit_cnt = sum(1 for f in findings if f["severity"] == "critical")
    warn_cnt = sum(1 for f in findings if f["severity"] == "warn")
    info_cnt = sum(1 for f in findings if f["severity"] == "info")

    if crit_cnt > 0:
        summary_level = "critical"
    elif warn_cnt > 0:
        summary_level = "warn"
    else:
        summary_level = "ok"

    return {
        "ok": True,
        "game_dir": str(resolved_game_dir),
        "input_game_dir": str(dir_info["input_dir"]),
        "via_symlink_wrapper": bool(dir_info["via_symlink_wrapper"]),
        "summary_level": summary_level,
        "findings_count": {
            "critical": crit_cnt,
            "warn": warn_cnt,
            "info": info_cnt,
        },
        "findings": findings,
        "laa": laa,
        "save_map": save_map,
        "errors_log": errors_log,
        "live": live,
    }


__all__ = [
    "VxAceDoctorError",
    "diagnose_live_process",
    "diagnose_save_and_map",
    "inspect_pe_laa",
    "parse_errors_log",
    "run_vxace_doctor",
]
