"""Read mbmap v2 register maps (https://github.com/nobrega8/mbmap-library).

An mbmap file describes a device: named registers with their area, address,
data type, scale, unit and byte/word order. This module loads such a file and
decodes raw register words into engineering values; it does no I/O with the
device, so it can be tested without one.
"""

import json
import struct
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional

AREAS = ("coil", "discrete", "input", "holding")

# type -> (struct code, registers)
_NUMERIC = {
    "uint16": ("H", 1), "int16": ("h", 1),
    "uint32": ("I", 2), "int32": ("i", 2),
    "uint64": ("Q", 4), "int64": ("q", 4),
    "float32": ("f", 2), "float64": ("d", 4),
}


class MbmapError(ValueError):
    """The file is not an mbmap v2 map this module can read."""


@dataclass
class Register:
    name: str
    area: str
    address: int  # zero-based, as sent on the wire
    type: str
    length: int = 1  # registers (strings) or 1
    bit: Optional[int] = None
    bits: Optional[int] = None
    scale: float = 1.0
    offset: float = 0.0
    unit: str = ""
    group: str = ""
    byte_little: bool = False
    word_little: bool = False
    enum: Dict[int, str] = field(default_factory=dict)
    scale_factor: Optional[str] = None
    has_parts: bool = False

    @property
    def count(self) -> int:
        """Registers (or bits, for coils and discrete inputs) one read needs."""
        if self.area in ("coil", "discrete"):
            return 1
        if self.type == "string":
            return self.length
        if self.type == "bool" or self.bit is not None:
            return 1
        return _NUMERIC[self.type][1]


@dataclass
class MbmapFile:
    vendor: str
    model: str
    unit_id: int
    registers: List[Register]


def _int(value, what: str) -> int:
    """An integer written as a JSON integer, a decimal string or a 0x string."""
    if isinstance(value, bool):
        raise MbmapError("%s is not an integer" % what)
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value, 0)
        except ValueError:
            pass
    raise MbmapError("%s is not an integer" % what)


def _enum(value, enums: dict, where: str) -> Dict[int, str]:
    if value is None:
        return {}
    table = enums.get(value) if isinstance(value, str) else value
    if not isinstance(table, dict):
        raise MbmapError("%s: unknown enum %r" % (where, value))
    return {_int(k, where + " enum key"): str(v) for k, v in table.items()}


def parse(doc) -> MbmapFile:
    """Build an MbmapFile from a parsed JSON document."""
    if not isinstance(doc, dict) or "mbmap" not in doc:
        raise MbmapError("not an mbmap file (no \"mbmap\" key)")
    if doc["mbmap"] != 2:
        raise MbmapError("mbmap version %r: only version 2 is read" % (doc["mbmap"],))
    regs = doc.get("registers")
    if not isinstance(regs, list):
        raise MbmapError("\"registers\" is missing")

    base = 1 if doc.get("address_base") == 1 else 0
    file_bl = doc.get("byte_order") == "little"
    file_wl = doc.get("word_order") == "little"
    enums = doc.get("enums") if isinstance(doc.get("enums"), dict) else {}

    out = []
    for i, r in enumerate(regs):
        where = "registers[%d]" % i
        if not isinstance(r, dict):
            raise MbmapError("%s is not an object" % where)
        name = r.get("name")
        if not isinstance(name, str) or not name:
            raise MbmapError("%s has no name" % where)
        area = r.get("area")
        if area not in AREAS:
            raise MbmapError("%s (%s): unknown area %r" % (where, name, area))
        rtype = r.get("type")
        if rtype != "bool" and rtype != "string" and rtype not in _NUMERIC:
            raise MbmapError("%s (%s): unknown type %r" % (where, name, rtype))
        address = _int(r.get("address"), where + " address") - base
        if not 0 <= address <= 0xFFFF:
            raise MbmapError("%s (%s): address outside 0-65535" % (where, name))
        length = 1
        if rtype == "string":
            length = _int(r.get("length"), where + " length")
            if length < 1:
                raise MbmapError("%s (%s): bad string length" % (where, name))
        out.append(Register(
            name=name, area=area, address=address, type=rtype, length=length,
            bit=_int(r["bit"], where + " bit") if "bit" in r else None,
            bits=_int(r["bits"], where + " bits") if "bits" in r else None,
            scale=float(r.get("scale", 1)), offset=float(r.get("offset", 0)),
            unit=str(r.get("unit", "")), group=str(r.get("group", "")),
            byte_little=(r.get("byte_order") == "little") if "byte_order" in r else file_bl,
            word_little=(r.get("word_order") == "little") if "word_order" in r else file_wl,
            enum=_enum(r.get("enum"), enums, where),
            scale_factor=r.get("scale_factor"),
            has_parts="parts" in r,
        ))
    return MbmapFile(
        vendor=str(doc.get("vendor", "")),
        model=str(doc.get("model", "")),
        unit_id=_int(doc.get("unit_id", 1), "unit_id"),
        registers=out,
    )


def load(path: str) -> MbmapFile:
    """Read an mbmap v2 file from disk."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise MbmapError("%s: %s" % (path, exc))
    return parse(doc)


def _wire_bytes(reg: Register, words: List[int]) -> bytes:
    """Words as sent on the wire, rearranged into most-significant-first order."""
    ordered = list(reversed(words)) if reg.word_little else list(words)
    data = b"".join(struct.pack(">H", w & 0xFFFF) for w in ordered)
    if reg.byte_little:
        data = b"".join(data[i:i + 2][::-1] for i in range(0, len(data), 2))
    return data


def _tidy(value: float):
    """12 significant digits, and an int when the value is whole."""
    value = float(format(value, ".12g"))
    return int(value) if value.is_integer() and abs(value) < 1e15 else value


def decode(reg: Register, raw, exponent: Optional[int] = None):
    """Decode what a read returned into the register's value.

    `raw` is the list of register words (or the bool of a coil/discrete input).
    `exponent` is the value of the register named by `scale_factor`, if any.
    Returns the label of an `enum` when the raw value has one, a string for
    `string` registers, a bool for bool registers, else a number.
    """
    if reg.area in ("coil", "discrete"):
        return bool(raw)
    words = list(raw)
    if reg.type == "string":
        data = _wire_bytes(replace(reg, word_little=False), words)
        return data.decode("ascii", errors="replace").rstrip("\x00 ")
    if reg.type == "bool" or reg.bit is not None:
        word = struct.unpack(">H", _wire_bytes(reg, words[:1]))[0]
        width = reg.bits if reg.bits else 1
        field_value = (word >> (reg.bit or 0)) & ((1 << width) - 1)
        if reg.type == "bool":
            return reg.enum.get(int(field_value), bool(field_value))
        number = field_value
    else:
        code, _ = _NUMERIC[reg.type]
        number = struct.unpack(">" + code, _wire_bytes(reg, words))[0]
    if not isinstance(number, float) and number in reg.enum:
        return reg.enum[number]
    scale = reg.scale * (10.0 ** exponent if exponent is not None else 1.0)
    if scale == 1.0 and reg.offset == 0.0 and not isinstance(number, float):
        return number
    return _tidy(number * scale + reg.offset)
