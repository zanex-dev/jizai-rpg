"""纯标准库 Ruby Marshal 4.8 无损解析、字节区间跟踪与原位补丁引擎。

用于 RPG Maker VX Ace（RGSS3 / Ruby 1.9.2）`.rvdata2` 数据库与存档文件的
无损读取、精确字节区间改写、全量结构回读校验及洁净室测试夹具合成。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import math
from typing import Any


MARSHAL_HEADER = b"\x04\x08"
_LONG_MIN = -0x80000000
_LONG_MAX = 0x7FFFFFFF

_RUBY_ENCODING_ALIASES: dict[str, str] = {
    "us-ascii": "ascii",
    "sjis": "shift_jis",
    "shift_jis": "shift_jis",
    "shift-jis": "shift_jis",
    "windows-31j": "cp932",
    "cp932": "cp932",
    "cswindows31j": "cp932",
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "gbk": "gbk",
    "gb18030": "gb18030",
    "euc-jp": "euc_jp",
    "eucjp": "euc_jp",
}
_RUBY_BINARY_ENCODINGS: frozenset[str] = frozenset({"ascii-8bit", "binary"})


class MarshalError(ValueError):
    """Ruby Marshal 4.8 解码、编码、补丁或完整性校验错误。"""


def encode_marshal_long(n: int) -> bytes:
    """将带符号 32 位整数编码为 Ruby Marshal 4.8 变长整型字节序列。

    与 Ruby `marshal.c` 的 `w_long` / `r_long` 逐字节互逆，支持完整正负数范围
    `[-2**31, 2**31 - 1]`。
    """
    if isinstance(n, bool) or not isinstance(n, int):
        raise MarshalError(f"Expected int for marshal long, got {type(n).__name__}")
    if n < _LONG_MIN or n > _LONG_MAX:
        raise MarshalError(f"Integer out of Ruby Marshal 32-bit long range: {n}")

    if n == 0:
        return b"\x00"
    if 0 < n <= 122:
        return bytes([n + 5])
    if -123 <= n < 0:
        return bytes([(n - 5) & 0xFF])

    if n > 0:
        if n <= 0xFF:
            return b"\x01" + n.to_bytes(1, "little")
        if n <= 0xFFFF:
            return b"\x02" + n.to_bytes(2, "little")
        if n <= 0xFFFFFF:
            return b"\x03" + n.to_bytes(3, "little")
        return b"\x04" + n.to_bytes(4, "little")

    # n <= -124：采用 Ruby 补码小端编码，首字节为 -字节数（0xFF..-4 -> 0xFC）
    if n >= -0x100:
        return b"\xff" + (n & 0xFF).to_bytes(1, "little")
    if n >= -0x10000:
        return b"\xfe" + (n & 0xFFFF).to_bytes(2, "little")
    if n >= -0x1000000:
        return b"\xfd" + (n & 0xFFFFFF).to_bytes(3, "little")
    return b"\xfc" + (n & 0xFFFFFFFF).to_bytes(4, "little")


def encode_fixnum(n: int) -> bytes:
    """编码完整的 Ruby Marshal Fixnum token（`i<long>`）。"""
    return b"i" + encode_marshal_long(n)


def encode_bool(value: bool) -> bytes:
    """编码 Ruby Marshal 布尔 token（`T` 或 `F`）。"""
    if not isinstance(value, bool):
        raise MarshalError(f"Expected bool, got {type(value).__name__}")
    return b"T" if value else b"F"


def encode_str_payload(text: str, encoding: str = "utf-8") -> bytes:
    """编码 Ruby Marshal 字符串的 `<long><bytes>` 载荷（不含起始 `"` 标签）。"""
    if not isinstance(text, str):
        raise MarshalError(f"Expected str, got {type(text).__name__}")
    raw = text.encode(encoding)
    return encode_marshal_long(len(raw)) + raw


def encode_float_payload(value: float) -> bytes:
    """编码 Ruby Marshal Float 的 `<long><ascii>` 载荷（不含起始 `f` 标签）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MarshalError(f"Expected float/int, got {type(value).__name__}")
    fval = float(value)
    if fval != fval:
        raw = b"nan"
    elif fval == float("inf"):
        raw = b"inf"
    elif fval == float("-inf"):
        raw = b"-inf"
    else:
        raw = repr(fval).encode("ascii")
    return encode_marshal_long(len(raw)) + raw


class MarshalReader:
    """完整的只读 Ruby Marshal 4.8 解析器，记录所有节点与标量的精确字节区间。

    节点表示约定：
    - `('NIL', start, end)`
    - `('BOOL', True | False, start, end)`
    - `('INT', value, start, end)`
    - `('STR', raw_bytes, str_start, str_end)`  (`str_start` 指向 `"` 后的长度字节)
    - `('FLOAT', raw_bytes, float_start, float_end)`  (`float_start` 指向 `f` 后的长度字节)
    - `('BIGNUM', sign, raw_bytes, start, end)`
    - `('REGEXP', raw_bytes, opts, start, end)`
    - `('SYM', name, start, end)`
    - `('LINK', obj_idx, start, end)`
    - `('IVAR', inner, ivars_dict, start, end)`
    - `('ARRAY', items, start, end, count_start, count_end)`
    - `('HASH', pairs, start, end, count_start, count_end, entries_end, has_default, default_val)`
    - `('OBJ', cls_name, ivars_dict, start, end)`
    - `('USERDEF', cls_name, raw_bytes, start, end)`
    - `('USERMARSHAL', cls_name, inner, start, end)`
    - `('STRUCT', cls_name, members_dict, start, end)`
    - `('USERCLASS', cls_name, inner, start, end)`
    - `('EXTENDED', mod_name, inner, start, end)`
    - `('CLASSMOD', tag_char, name, start, end)`
    - `('DATA', cls_name, inner, start, end)`
    """

    def __init__(self, data: bytes) -> None:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise MarshalError(f"Expected bytes-like data, got {type(data).__name__}")
        self.data: bytes = bytes(data)
        self.pos: int = 0
        self.symbols: list[str] = []
        self.symbol_def_offsets: dict[str, int] = {}
        self.objects: list[Any] = []
        self.link_ref_counts: dict[int, int] = {}
        self._node_slots: dict[int, int] = {}
        if len(self.data) < 2 or self.data[:2] != MARSHAL_HEADER:
            raise MarshalError(f"Unsupported marshal version: {self.data[:2]!r}")
        self.pos = 2

    def _record_object(self, obj: Any) -> int:
        slot = len(self.objects)
        self.objects.append(obj)
        self._node_slots[id(obj)] = slot
        return slot

    def _set_object(self, slot: int, obj: Any) -> None:
        self.objects[slot] = obj
        self._node_slots[id(obj)] = slot

    def find_object_slot(self, node: Any) -> int | None:
        """返回 AST 节点对应的对象表槽位号（支持 `LINK`、外层包装节点及其直接内层节点）。"""
        if isinstance(node, tuple) and node and node[0] == "LINK":
            idx = node[1]
            if 0 <= idx < len(self.objects):
                return idx
            return None
        return self._node_slots.get(id(node))

    def object_use_count(self, slot: int) -> int:
        """返回指定对象槽位在当前 chunk 内的总引用次数（首次定义 + 全部 `LINK` 引用）。"""
        if slot < 0 or slot >= len(self.objects):
            return 0
        return 1 + self.link_ref_counts.get(slot, 0)

    def read_byte(self) -> int:
        if self.pos >= len(self.data):
            raise MarshalError(f"Unexpected EOF at offset {self.pos}")
        b = self.data[self.pos]
        self.pos += 1
        return b

    def read_bytes(self, n: int) -> bytes:
        if n < 0:
            raise MarshalError(f"Negative byte length {n} at offset {self.pos}")
        end = self.pos + n
        if end > len(self.data):
            raise MarshalError(
                f"Unexpected EOF: need {n} bytes at {self.pos}, only {len(self.data) - self.pos} left"
            )
        res = self.data[self.pos : end]
        self.pos = end
        return res

    def read_long(self) -> int:
        c = self.read_byte()
        if c >= 128:
            c -= 256
        if c == 0:
            return 0
        if c > 0:
            if 4 < c < 128:
                return c - 5
            x = 0
            for i in range(c):
                x |= self.read_byte() << (8 * i)
            return x
        if -129 < c < -4:
            return c + 5
        n = -c
        x = -1
        for i in range(n):
            x &= ~(0xFF << (8 * i))
            x |= self.read_byte() << (8 * i)
        return x

    def _register_symbol(self, sym: str, def_offset: int) -> str:
        self.symbols.append(sym)
        self.symbol_def_offsets.setdefault(sym, def_offset)
        return sym

    def _lookup_symbol(self, idx: int, at_offset: int) -> str:
        if idx < 0 or idx >= len(self.symbols):
            raise MarshalError(
                f"Invalid symlink index {idx} (symbols={len(self.symbols)}) at offset {at_offset}"
            )
        return self.symbols[idx]

    def read_symbol(self) -> str:
        start = self.pos
        t = self.read_byte()
        if t == ord(":"):
            n = self.read_long()
            s = self.read_bytes(n).decode("utf-8", "replace")
            return self._register_symbol(s, start)
        if t == ord(";"):
            idx = self.read_long()
            return self._lookup_symbol(idx, start)
        if t == ord("I"):
            # 极少数非 ASCII 符号被 IVAR 包裹
            inner_sym = self.read_symbol()
            n_ivars = self.read_long()
            for _ in range(n_ivars):
                _ = self.read_symbol()
                _ = self.read_object()
            return inner_sym
        raise MarshalError(f"Expected symbol (: or ;) at {start}, got {chr(t)!r} (0x{t:02x})")

    def read_object(self) -> Any:
        start = self.pos
        t = self.read_byte()

        if t == ord("0"):
            return ("NIL", start, self.pos)
        if t == ord("T"):
            return ("BOOL", True, start, self.pos)
        if t == ord("F"):
            return ("BOOL", False, start, self.pos)
        if t == ord("i"):
            val = self.read_long()
            return ("INT", val, start, self.pos)
        if t == ord(":"):
            n = self.read_long()
            s = self.read_bytes(n).decode("utf-8", "replace")
            self._register_symbol(s, start)
            return ("SYM", s, start, self.pos)
        if t == ord(";"):
            idx = self.read_long()
            s = self._lookup_symbol(idx, start)
            return ("SYM", s, start, self.pos)
        if t == ord("@"):
            idx = self.read_long()
            if idx < 0:
                raise MarshalError(f"Negative object link index {idx} at offset {start}")
            self.link_ref_counts[idx] = self.link_ref_counts.get(idx, 0) + 1
            return ("LINK", idx, start, self.pos)
        if t == ord("I"):
            # IVAR 包装器不独立占对象表槽位，内层对象按各自规则占槽；
            # 读完外层包装后回写槽位，确保经 LINK 解析仍保留编码与 ivars 信息。
            slot_before = len(self.objects)
            inner = self.read_object()
            inner_slot = (
                slot_before
                if (len(self.objects) > slot_before and self.objects[slot_before] is inner)
                else None
            )
            n_ivars = self.read_long()
            ivars: dict[str, Any] = {}
            for _ in range(n_ivars):
                k = self.read_symbol()
                v = self.read_object()
                ivars[k] = v
            obj = ("IVAR", inner, ivars, start, self.pos)
            if inner_slot is not None:
                self._set_object(inner_slot, obj)
            return obj
        if t == ord('"'):
            str_start = self.pos  # 指向长度字段起始字节
            n = self.read_long()
            raw = self.read_bytes(n)
            str_end = self.pos
            obj = ("STR", raw, str_start, str_end)
            self._record_object(obj)
            return obj
        if t == ord("f"):
            float_start = self.pos
            n = self.read_long()
            raw = self.read_bytes(n)
            float_end = self.pos
            obj = ("FLOAT", raw, float_start, float_end)
            self._record_object(obj)
            return obj
        if t == ord("l"):
            sign = chr(self.read_byte())
            n_shorts = self.read_long()
            raw = self.read_bytes(n_shorts * 2)
            obj = ("BIGNUM", sign, raw, start, self.pos)
            self._record_object(obj)
            return obj
        if t == ord("/"):
            n = self.read_long()
            raw = self.read_bytes(n)
            opts = self.read_byte()
            obj = ("REGEXP", raw, opts, start, self.pos)
            self._record_object(obj)
            return obj
        if t == ord("["):
            count_start = self.pos
            n = self.read_long()
            count_end = self.pos
            arr: list[Any] = []
            slot = len(self.objects)
            self.objects.append(None)
            for _ in range(n):
                arr.append(self.read_object())
            obj = ("ARRAY", arr, start, self.pos, count_start, count_end)
            self._set_object(slot, obj)
            return obj
        if t == ord("{") or t == ord("}"):
            count_start = self.pos
            n = self.read_long()
            count_end = self.pos
            pairs: list[tuple[Any, Any]] = []
            slot = len(self.objects)
            self.objects.append(None)
            for _ in range(n):
                k = self.read_object()
                v = self.read_object()
                pairs.append((k, v))
            entries_end = self.pos
            has_default = t == ord("}")
            default_val = self.read_object() if has_default else None
            obj = (
                "HASH",
                pairs,
                start,
                self.pos,
                count_start,
                count_end,
                entries_end,
                has_default,
                default_val,
            )
            self._set_object(slot, obj)
            return obj
        if t == ord("o"):
            cls = self.read_symbol()
            n = self.read_long()
            ivars = {}
            slot = len(self.objects)
            self.objects.append(None)
            for _ in range(n):
                k = self.read_symbol()
                v = self.read_object()
                ivars[k] = v
            obj = ("OBJ", cls, ivars, start, self.pos)
            self._set_object(slot, obj)
            return obj
        if t == ord("u"):
            cls = self.read_symbol()
            n = self.read_long()
            raw = self.read_bytes(n)
            obj = ("USERDEF", cls, raw, start, self.pos)
            self._record_object(obj)
            return obj
        if t == ord("U"):
            cls = self.read_symbol()
            slot = len(self.objects)
            self.objects.append(None)
            inner = self.read_object()
            obj = ("USERMARSHAL", cls, inner, start, self.pos)
            self._set_object(slot, obj)
            return obj
        if t == ord("S"):
            cls = self.read_symbol()
            n = self.read_long()
            members: dict[str, Any] = {}
            slot = len(self.objects)
            self.objects.append(None)
            for _ in range(n):
                k = self.read_symbol()
                v = self.read_object()
                members[k] = v
            obj = ("STRUCT", cls, members, start, self.pos)
            self._set_object(slot, obj)
            return obj
        if t == ord("C"):
            cls = self.read_symbol()
            slot_before = len(self.objects)
            inner = self.read_object()
            inner_slot = (
                slot_before
                if (len(self.objects) > slot_before and self.objects[slot_before] is inner)
                else None
            )
            # C 包裹内建对象，读完后回写槽位以保留子类名
            obj = ("USERCLASS", cls, inner, start, self.pos)
            if inner_slot is not None:
                self._set_object(inner_slot, obj)
            return obj
        if t == ord("e"):
            mod = self.read_symbol()
            slot_before = len(self.objects)
            inner = self.read_object()
            inner_slot = (
                slot_before
                if (len(self.objects) > slot_before and self.objects[slot_before] is inner)
                else None
            )
            obj = ("EXTENDED", mod, inner, start, self.pos)
            if inner_slot is not None:
                self._set_object(inner_slot, obj)
            return obj
        if t in (ord("c"), ord("m"), ord("M")):
            n = self.read_long()
            name = self.read_bytes(n).decode("utf-8", "replace")
            obj = ("CLASSMOD", chr(t), name, start, self.pos)
            self._record_object(obj)
            return obj
        if t == ord("d"):
            cls = self.read_symbol()
            slot = len(self.objects)
            self.objects.append(None)
            inner = self.read_object()
            obj = ("DATA", cls, inner, start, self.pos)
            self._set_object(slot, obj)
            return obj

        raise MarshalError(f"Unknown type tag {chr(t)!r} (0x{t:02x}) at pos {start}")


def resolve_link(val: Any, reader: MarshalReader | None) -> Any:
    """安全追踪 Ruby Marshal `LINK`（`@idx`）引用，内置环检测防止死循环。"""
    if reader is None:
        return val
    seen: set[int] = set()
    cur = val
    while isinstance(cur, tuple) and cur and cur[0] == "LINK":
        idx = cur[1]
        if idx in seen:
            raise MarshalError(f"Cyclic object link detected at index {idx}")
        if idx < 0 or idx >= len(reader.objects):
            raise MarshalError(
                f"Object link index {idx} out of range (objects={len(reader.objects)})"
            )
        seen.add(idx)
        cur = reader.objects[idx]
    return cur


def node_span(node: Any) -> tuple[int, int]:
    """返回任意 Marshal 节点在当前 chunk 内的完整 token 字节区间 `(start, end)`。"""
    if not isinstance(node, tuple) or not node:
        raise MarshalError(f"Expected Marshal AST node tuple, got {type(node).__name__}")
    tag = node[0]
    if tag == "NIL":
        return node[1], node[2]
    if tag in ("BOOL", "INT", "SYM", "LINK"):
        return node[2], node[3]
    if tag in ("STR", "FLOAT"):
        # STR/FLOAT 存的是载荷起点（tag 字节之后），整 token 起点为其前 1 字节
        return node[2] - 1, node[3]
    if tag in ("ARRAY", "HASH"):
        return node[2], node[3]
    if tag in ("IVAR", "OBJ", "USERDEF", "USERMARSHAL", "STRUCT", "USERCLASS", "EXTENDED", "CLASSMOD", "DATA"):
        return node[3], node[4]
    if tag in ("BIGNUM", "REGEXP"):
        return node[3], node[4]
    raise MarshalError(f"Unsupported Marshal node tag for span: {tag!r}")


def _extract_encoding_str_info(
    enc_node: Any,
    reader: MarshalReader | None,
) -> tuple[str, int, int] | None:
    """提取 `:encoding` 节点中的编码名称及载荷字节区间 `(enc_name, s_start, s_end)`。"""
    resolved = resolve_link(enc_node, reader)
    if not (isinstance(resolved, tuple) and resolved):
        return None
    str_node = resolved
    if resolved[0] == "IVAR" and isinstance(resolved[1], tuple) and resolved[1] and resolved[1][0] == "STR":
        str_node = resolved[1]
    if str_node[0] != "STR":
        return None
    enc_name = str_node[1].decode("ascii", "ignore").strip()
    return enc_name, str_node[2], str_node[3]


def _decode_str_bytes(
    raw: bytes,
    ivars: dict[str, Any] | None,
    reader: MarshalReader | None = None,
) -> str:
    if ivars:
        enc_info = _extract_encoding_str_info(ivars.get("encoding"), reader)
        if enc_info is not None:
            enc_name = enc_info[0]
            enc_key = enc_name.lower()
            if enc_name and enc_key not in _RUBY_BINARY_ENCODINGS:
                py_enc = _RUBY_ENCODING_ALIASES.get(enc_key, enc_name)
                try:
                    return raw.decode(py_enc, "replace")
                except LookupError:
                    pass
    return raw.decode("utf-8", "replace")


def unwrap_str(
    val: Any,
    reader: MarshalReader | None = None,
) -> tuple[str | None, int | None, int | None, dict[str, Any] | None]:
    """解包 `STR` / `IVAR(STR)`（可选跟随 `LINK`）。

    返回 `(text, str_start, str_end, ivars)`：
    - `str_start` 与 `str_end` 指向 `"` 之后的 `<long><bytes>` 载荷字节区间，
      可直接用 `encode_str_payload(new_text)` 原位替换而不改动对象表与符号表索引。
    """
    node = resolve_link(val, reader)
    if isinstance(node, tuple) and node:
        if node[0] == "IVAR" and isinstance(node[1], tuple) and node[1] and node[1][0] == "STR":
            inner = node[1]
            ivars = node[2]
            return _decode_str_bytes(inner[1], ivars, reader), inner[2], inner[3], ivars
        if node[0] == "STR":
            return node[1].decode("utf-8", "replace"), node[2], node[3], None
    return None, None, None, None


def _decode_bignum(sign: Any, raw: Any) -> int | None:
    if not isinstance(raw, (bytes, bytearray)):
        return None
    mag = int.from_bytes(raw, "little")
    return -mag if sign == "-" else mag


def unwrap_int(val: Any, reader: MarshalReader | None = None) -> int | None:
    """解包 `INT` / `BIGNUM` 节点为 Python `int`（忽略 `bool`）。"""
    node = resolve_link(val, reader)
    if isinstance(node, tuple) and node:
        if node[0] == "INT":
            return int(node[1])
        if node[0] == "BIGNUM" and len(node) >= 3:
            return _decode_bignum(node[1], node[2])
    if isinstance(node, int) and not isinstance(node, bool):
        return node
    return None


def unwrap_bool(val: Any, reader: MarshalReader | None = None) -> bool | None:
    """解包 `BOOL` 节点为 Python `bool`。"""
    node = resolve_link(val, reader)
    if isinstance(node, tuple) and node and node[0] == "BOOL":
        return bool(node[1])
    if isinstance(node, bool):
        return node
    return None


def unwrap_float(val: Any, reader: MarshalReader | None = None) -> float | None:
    """解包 `FLOAT` 节点为 Python `float`。"""
    node = resolve_link(val, reader)
    if isinstance(node, tuple) and node and node[0] == "FLOAT":
        raw_str = node[1].decode("ascii", "replace").split("\x00", 1)[0]
        try:
            return float(raw_str)
        except ValueError:
            return None
    if isinstance(node, float):
        return node
    return None


def unwrap_scalar(val: Any, reader: MarshalReader | None = None) -> Any:
    """解包常见标量节点为 100% JSON 安全的 Python 值（支持 BIGNUM，避免泄漏原始 bytes/AST 元组）。"""
    node = resolve_link(val, reader)
    if node is None:
        return None
    if isinstance(node, (bool, int, str)):
        return node
    if isinstance(node, float):
        return node if math.isfinite(node) else str(node)
    if isinstance(node, (bytes, bytearray)):
        return f"<BYTES:{len(node)}>"
    if isinstance(node, tuple) and node:
        tag = node[0]
        if tag == "NIL":
            return None
        if tag == "BOOL":
            return bool(node[1])
        if tag == "INT":
            return int(node[1])
        if tag == "BIGNUM" and len(node) >= 3:
            decoded = _decode_bignum(node[1], node[2])
            return decoded if decoded is not None else "<BIGNUM>"
        if tag == "FLOAT":
            fval = unwrap_float(node)
            if fval is None:
                return None
            return fval if math.isfinite(fval) else str(fval)
        if tag == "STR" or (tag == "IVAR" and isinstance(node[1], tuple) and node[1] and node[1][0] == "STR"):
            return unwrap_str(node, reader)[0]
        if tag == "SYM":
            return node[1]
        if tag == "ARRAY":
            return f"<ARRAY:{len(node[1])}>"
        if tag == "HASH":
            return f"<HASH:{len(node[1])}>"
        if tag in ("OBJ", "USERDEF", "USERMARSHAL", "STRUCT", "USERCLASS", "CLASSMOD", "DATA"):
            return f"<{tag}:{node[1]}>"
        if tag == "REGEXP":
            return f"<REGEXP:{len(node[1]) if isinstance(node[1], (bytes, bytearray)) else 0}>"
        return f"<{tag}>"
    return str(node)


def is_nil_node(val: Any) -> bool:
    """判断节点是否为 Ruby `nil`（`('NIL', ...)` 或 Python `None`）。"""
    return val is None or (isinstance(val, tuple) and bool(val) and val[0] == "NIL")


def parse_all_chunks(data: bytes) -> list[tuple[int, Any, MarshalReader]]:
    """连续解析字节流中的全部 Ruby Marshal 4.8 chunk 并严格校验抵达 EOF。

    返回 `[(base_offset, root_obj, reader), ...]`。
    """
    if not data:
        raise MarshalError("Empty marshal stream")
    chunks: list[tuple[int, Any, MarshalReader]] = []
    pos = 0
    total = len(data)
    while pos < total:
        sr = MarshalReader(data[pos:])
        obj = sr.read_object()
        if sr.pos <= 2:
            raise MarshalError(f"Zero-progress Marshal chunk at offset {pos}")
        chunks.append((pos, obj, sr))
        pos += sr.pos
    if pos != total:
        raise MarshalError(f"Did not reach EOF cleanly: {pos}/{total}")
    return chunks


def build_str_patch(
    base_off: int,
    node: Any,
    reader: MarshalReader,
    new_text: str,
) -> tuple[int, int, bytes] | None:
    """为字符串节点构造无损原位字节补丁 `(abs_start, abs_end, new_bytes)`。

    - 若文本未变化返回 `None`。
    - 自动处理 `IVAR(STR)`（`:E` 与 `:encoding`）、`LINK -> IVAR(STR)` 以及裸 `STR`：
      - 带 `:encoding`（如 `Shift_JIS` / `Windows-31J` / `GBK`）时先尝试按原编码无损写回；
        若原编码无法无损表示 `new_text`，仅当该 `:encoding` 串无外部共享 `LINK` 时同步升级为
        `"UTF-8"`，否则抛 `MarshalError` 拒绝；
      - 裸 `STR` 写入非 ASCII 文本时，仅当直接访问且此前已定义 `:E` 才升级为
        `I"<payload>\x06;<e_idx>T`（零新增对象/符号），否则抛 `MarshalError` 拒绝。
    """
    if not isinstance(new_text, str):
        raise MarshalError(f"Expected str for new_text, got {type(new_text).__name__}")
    target = resolve_link(node, reader)
    is_ivar = isinstance(target, tuple) and bool(target) and target[0] == "IVAR"
    cur_str, s_start, s_end, ivars = unwrap_str(target, reader)
    if cur_str is None or s_start is None or s_end is None:
        raise MarshalError(f"Target node is not a string: {target!r}")
    if cur_str == new_text:
        return None

    if is_ivar:
        assert ivars is not None
        if "encoding" in ivars:
            enc_raw_node = ivars["encoding"]
            enc_info = _extract_encoding_str_info(enc_raw_node, reader)
            if enc_info is None:
                raise MarshalError(f"IVAR(STR) :encoding metadata is not a string: {enc_raw_node!r}")
            enc_name, enc_s_start, enc_s_end = enc_info
            enc_key = enc_name.lower()

            encoded_orig: bytes | None = None
            if enc_key in _RUBY_BINARY_ENCODINGS:
                if new_text.isascii():
                    encoded_orig = new_text.encode("ascii")
            elif enc_name:
                py_enc = _RUBY_ENCODING_ALIASES.get(enc_key, enc_name)
                try:
                    cand = new_text.encode(py_enc)
                    if cand.decode(py_enc) == new_text:
                        encoded_orig = cand
                except (LookupError, UnicodeEncodeError, UnicodeDecodeError):
                    encoded_orig = None

            if encoded_orig is not None:
                payload = encode_marshal_long(len(encoded_orig)) + encoded_orig
                return base_off + s_start, base_off + s_end, payload

            # 原编码无法无损表示 new_text：仅当 :encoding 串内联且无外部共享 LINK 时升级为 "UTF-8"
            is_enc_link = isinstance(enc_raw_node, tuple) and bool(enc_raw_node) and enc_raw_node[0] == "LINK"
            enc_slot = None if is_enc_link else reader.find_object_slot(enc_raw_node)
            enc_has_external_link = (
                is_enc_link
                or enc_slot is None
                or reader.link_ref_counts.get(enc_slot, 0) > 0
            )
            if enc_has_external_link or enc_s_start < s_end or enc_s_end > target[4]:
                raise MarshalError(
                    f"Cannot encode text with {enc_name!r} and cannot upgrade shared or non-inline :encoding to UTF-8"
                )
            utf8_payload = encode_str_payload(new_text, "utf-8")
            enc_utf8_payload = encode_str_payload("UTF-8", "ascii")
            mid = reader.data[s_end:enc_s_start]
            return base_off + s_start, base_off + enc_s_end, utf8_payload + mid + enc_utf8_payload

        if "E" in ivars:
            e_node = ivars["E"]
            e_val = unwrap_bool(e_node, reader)
            if e_val is True:
                return base_off + s_start, base_off + s_end, encode_str_payload(new_text, "utf-8")
            if new_text.isascii():
                return base_off + s_start, base_off + s_end, encode_str_payload(new_text, "ascii")
            if (
                e_val is False
                and isinstance(e_node, tuple)
                and len(e_node) == 4
                and e_node[0] == "BOOL"
                and e_node[1] is False
                and e_node[2] >= s_end
            ):
                mid = reader.data[s_end : e_node[2]]
                return (
                    base_off + s_start,
                    base_off + e_node[3],
                    encode_str_payload(new_text, "utf-8") + mid + b"T",
                )
            raise MarshalError(
                f"Cannot safely upgrade IVAR(STR) :E metadata ({e_node!r}) for non-ASCII text"
            )

        if new_text.isascii():
            return base_off + s_start, base_off + s_end, encode_str_payload(new_text, "ascii")
        raise MarshalError("Cannot write non-ASCII text into IVAR(STR) without :E or :encoding metadata")

    # 裸 STR（无 IVAR 包装）
    if new_text.isascii():
        return base_off + s_start, base_off + s_end, encode_str_payload(new_text, "ascii")

    # 裸 STR 写入非 ASCII 时，仅当非 LINK 直接访问且此前已定义 :E 才合法升级为 UTF-8 IVAR
    is_direct_bare_str = isinstance(node, tuple) and bool(node) and node[0] == "STR"
    if is_direct_bare_str and "E" in reader.symbols:
        e_idx = reader.symbols.index("E")
        e_def_off = reader.symbol_def_offsets.get("E", len(reader.data))
        token_start = s_start - 1
        if e_def_off < token_start:
            payload = encode_str_payload(new_text, "utf-8")
            wrapped = (
                b'I"'
                + payload
                + encode_marshal_long(1)
                + b";"
                + encode_marshal_long(e_idx)
                + b"T"
            )
            return base_off + token_start, base_off + s_end, wrapped

    raise MarshalError(
        "Cannot write non-ASCII text to bare STR without prior :E symbol or when accessed via LINK"
    )


def apply_byte_patches(
    orig_data: bytes,
    patches: Sequence[tuple[int, int, bytes]],
    *,
    verify: bool = True,
    orig_chunks: Sequence[tuple[int, Any, MarshalReader]] | None = None,
) -> bytes:
    """按倒序防重叠应用字节补丁，并执行全量 Marshal 4.8 回读结构完整性校验。

    校验内容（`verify=True` 时）：
    1. 全部 chunk 无错解析且精确到达 EOF；
    2. chunk 数量与原始字节流完全一致；
    3. 每个 chunk 的 `len(objects)` 与 `len(symbols)` 与原始字节流完全一致，
       确保全文件所有 `@` (`LINK`) 与 `;` (`SYMLINK`) 索引零漂移。
    """
    data_len = len(orig_data)
    normalized: list[tuple[int, int, bytes]] = []
    for patch in patches:
        if len(patch) != 3:
            raise MarshalError(f"Patch must be a 3-tuple (start, end, bytes), got {patch!r}")
        start, end, replacement = patch
        if not isinstance(start, int) or not isinstance(end, int):
            raise MarshalError(f"Patch offsets must be ints: {patch!r}")
        if start < 0 or end < start or end > data_len:
            raise MarshalError(f"Patch range out of bounds: ({start}, {end}) for len={data_len}")
        if not isinstance(replacement, (bytes, bytearray)):
            raise MarshalError(f"Patch replacement must be bytes, got {type(replacement).__name__}")
        normalized.append((start, end, bytes(replacement)))

    # 排序、去重相同补丁、拒绝冲突或重叠区间
    normalized.sort(key=lambda item: (item[0], item[1]))
    deduped: list[tuple[int, int, bytes]] = []
    for start, end, repl in normalized:
        if deduped:
            prev_s, prev_e, prev_r = deduped[-1]
            if start == prev_s and end == prev_e:
                if repl == prev_r:
                    continue
                raise MarshalError(
                    f"Conflicting byte patches at ({start}, {end}): {prev_r!r} vs {repl!r}"
                )
            if start < prev_e:
                raise MarshalError(
                    f"Overlapping byte patches: ({prev_s}, {prev_e}) vs ({start}, {end})"
                )
        deduped.append((start, end, repl))

    if verify and orig_chunks is None:
        orig_chunks = parse_all_chunks(orig_data)

    if not deduped:
        return orig_data

    buf = bytearray(orig_data)
    for start, end, repl in reversed(deduped):
        buf[start:end] = repl
    new_data = bytes(buf)

    if verify:
        assert orig_chunks is not None
        new_chunks = parse_all_chunks(new_data)
        if len(new_chunks) != len(orig_chunks):
            raise MarshalError(
                f"Chunk count changed after patching: {len(orig_chunks)} -> {len(new_chunks)}"
            )
        for idx, ((_, _, sr_old), (_, _, sr_new)) in enumerate(zip(orig_chunks, new_chunks)):
            if len(sr_old.objects) != len(sr_new.objects):
                raise MarshalError(
                    f"Chunk {idx} objects count mismatch after patching: "
                    f"{len(sr_old.objects)} -> {len(sr_new.objects)}"
                )
            if len(sr_old.symbols) != len(sr_new.symbols):
                raise MarshalError(
                    f"Chunk {idx} symbols count mismatch after patching: "
                    f"{len(sr_old.symbols)} -> {len(sr_new.symbols)}"
                )

    return new_data


# ---------------------------------------------------------------------------
# 极简合成 Marshal 4.8 序列化器（供洁净室测试夹具构建 `.rvdata2`）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RubySymbol:
    """Ruby Symbol（`:name`）。"""

    name: str


@dataclass(frozen=True, slots=True)
class RubyRawStr:
    """裸字节串（无 `IVAR` UTF-8 编码包装的 `"`）。"""

    data: bytes


@dataclass(frozen=True, slots=True)
class RubyObject:
    """Ruby 对象实例（`o`）。"""

    class_name: str
    ivars: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RubyUserClass:
    """继承内建类的 Ruby 子类（`C`，如 `Item_List` 继承 `Array`）。"""

    class_name: str
    inner: Any


@dataclass(frozen=True, slots=True)
class RubyUserDef:
    """自定义 `_dump` 对象（`u`，如 `Table` / `Color` / `Tone`）。"""

    class_name: str
    raw: bytes


@dataclass(frozen=True, slots=True)
class RubyUserMarshal:
    """自定义 `marshal_dump` 对象（`U`）。"""

    class_name: str
    inner: Any


@dataclass(frozen=True, slots=True)
class RubyStruct:
    """Ruby Struct（`S`）。"""

    class_name: str
    members: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RubyHash:
    """支持可选默认值的 Ruby Hash（`{` / `}`）。"""

    items: Sequence[tuple[Any, Any]]
    has_default: bool = False
    default: Any = None


class RubyShared:
    """包装可在同一 chunk 中通过 `@idx`（`LINK`）被多处引用的共享对象。"""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value


class MarshalWriter:
    """极简 Ruby Marshal 4.8 写入器（自动管理符号表与 `RubyShared` 对象链接）。"""

    def __init__(self) -> None:
        self._buf = bytearray(MARSHAL_HEADER)
        self._symbols: dict[str, int] = {}
        self._obj_count: int = 0
        self._shared_slots: dict[int, int] = {}

    def _write_symbol(self, name: str) -> None:
        idx = self._symbols.get(name)
        if idx is not None:
            self._buf.append(ord(";"))
            self._buf.extend(encode_marshal_long(idx))
            return
        self._symbols[name] = len(self._symbols)
        raw = name.encode("utf-8")
        self._buf.append(ord(":"))
        self._buf.extend(encode_marshal_long(len(raw)))
        self._buf.extend(raw)

    def _alloc_obj(self) -> int:
        slot = self._obj_count
        self._obj_count += 1
        return slot

    def write_object(self, obj: Any) -> None:
        if isinstance(obj, RubyShared):
            key = id(obj)
            if key in self._shared_slots:
                self._buf.append(ord("@"))
                self._buf.extend(encode_marshal_long(self._shared_slots[key]))
                return
            slot = self._obj_count
            self._shared_slots[key] = slot
            self.write_object(obj.value)
            if self._obj_count <= slot:
                raise MarshalError("RubyShared can only wrap object-table-tracked values")
            return

        if obj is None:
            self._buf.append(ord("0"))
            return
        if isinstance(obj, bool):
            self._buf.append(ord("T") if obj else ord("F"))
            return
        if isinstance(obj, int):
            self._buf.extend(encode_fixnum(obj))
            return
        if isinstance(obj, float):
            self._alloc_obj()
            self._buf.append(ord("f"))
            self._buf.extend(encode_float_payload(obj))
            return
        if isinstance(obj, str):
            # Ruby 1.9+ UTF-8 字符串标准形式：I"<len><utf8>\x06:ET
            self._buf.append(ord("I"))
            self._alloc_obj()
            self._buf.append(ord('"'))
            self._buf.extend(encode_str_payload(obj, "utf-8"))
            self._buf.extend(encode_marshal_long(1))
            self._write_symbol("E")
            self._buf.append(ord("T"))
            return
        if isinstance(obj, RubyRawStr):
            self._alloc_obj()
            self._buf.append(ord('"'))
            self._buf.extend(encode_marshal_long(len(obj.data)))
            self._buf.extend(obj.data)
            return
        if isinstance(obj, bytes):
            self._alloc_obj()
            self._buf.append(ord('"'))
            self._buf.extend(encode_marshal_long(len(obj)))
            self._buf.extend(obj)
            return
        if isinstance(obj, RubySymbol):
            self._write_symbol(obj.name)
            return
        if isinstance(obj, list):
            self._alloc_obj()
            self._buf.append(ord("["))
            self._buf.extend(encode_marshal_long(len(obj)))
            for item in obj:
                self.write_object(item)
            return
        if isinstance(obj, dict):
            self._alloc_obj()
            self._buf.append(ord("{"))
            self._buf.extend(encode_marshal_long(len(obj)))
            for k, v in obj.items():
                self.write_object(k)
                self.write_object(v)
            return
        if isinstance(obj, RubyHash):
            self._alloc_obj()
            self._buf.append(ord("}") if obj.has_default else ord("{"))
            self._buf.extend(encode_marshal_long(len(obj.items)))
            for k, v in obj.items:
                self.write_object(k)
                self.write_object(v)
            if obj.has_default:
                self.write_object(obj.default)
            return
        if isinstance(obj, RubyObject):
            self._buf.append(ord("o"))
            self._write_symbol(obj.class_name)
            self._alloc_obj()
            self._buf.extend(encode_marshal_long(len(obj.ivars)))
            for k, v in obj.ivars.items():
                self._write_symbol(k)
                self.write_object(v)
            return
        if isinstance(obj, RubyUserClass):
            self._buf.append(ord("C"))
            self._write_symbol(obj.class_name)
            self.write_object(obj.inner)
            return
        if isinstance(obj, RubyUserDef):
            self._buf.append(ord("u"))
            self._write_symbol(obj.class_name)
            self._alloc_obj()
            self._buf.extend(encode_marshal_long(len(obj.raw)))
            self._buf.extend(obj.raw)
            return
        if isinstance(obj, RubyUserMarshal):
            self._buf.append(ord("U"))
            self._write_symbol(obj.class_name)
            self._alloc_obj()
            self.write_object(obj.inner)
            return
        if isinstance(obj, RubyStruct):
            self._buf.append(ord("S"))
            self._write_symbol(obj.class_name)
            self._alloc_obj()
            self._buf.extend(encode_marshal_long(len(obj.members)))
            for k, v in obj.members.items():
                self._write_symbol(k)
                self.write_object(v)
            return
        raise MarshalError(f"Unsupported type for MarshalWriter: {type(obj).__name__}")

    def to_bytes(self) -> bytes:
        return bytes(self._buf)


def dump_marshal(obj: Any) -> bytes:
    """序列化单个 Python/Ruby 包装对象为 Ruby Marshal 4.8 字节流。"""
    writer = MarshalWriter()
    writer.write_object(obj)
    return writer.to_bytes()


def dump_marshal_chunks(objs: Iterable[Any]) -> bytes:
    """将多个顶层对象依次编码并拼接为多 chunk Ruby Marshal 4.8 字节流。"""
    parts = [dump_marshal(obj) for obj in objs]
    if not parts:
        raise MarshalError("Cannot dump empty chunk sequence")
    return b"".join(parts)


__all__ = [
    "MARSHAL_HEADER",
    "MarshalError",
    "MarshalReader",
    "MarshalWriter",
    "RubyHash",
    "RubyObject",
    "RubyRawStr",
    "RubyShared",
    "RubyStruct",
    "RubySymbol",
    "RubyUserClass",
    "RubyUserDef",
    "RubyUserMarshal",
    "apply_byte_patches",
    "build_str_patch",
    "dump_marshal",
    "dump_marshal_chunks",
    "encode_bool",
    "encode_fixnum",
    "encode_float_payload",
    "encode_marshal_long",
    "encode_str_payload",
    "is_nil_node",
    "node_span",
    "parse_all_chunks",
    "resolve_link",
    "unwrap_bool",
    "unwrap_float",
    "unwrap_int",
    "unwrap_scalar",
    "unwrap_str",
]
