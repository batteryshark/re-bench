"""Flat DOS LE images for the static and emulation brokers.

Only contiguous, uncompressed pages with internal fixups are supported.
The 16-bit alias records preserve the offset view for static inspection;
the emulator executes flat 32-bit routines only.
"""
from collections import Counter
from dataclasses import dataclass
import struct


@dataclass
class Object:
    size: int
    base: int
    flags: int
    first: int
    pages: int
    data: bytearray


def load(raw: bytes, *, inventory=None):
    if len(raw) < 64 or raw[:2] != b"MZ":
        raise ValueError("missing DOS stub")
    header = struct.unpack_from("<I", raw, 60)[0]
    h = raw[header:]
    if len(h) < 132 or h[:4] != b"LE\0\0":
        raise ValueError("missing little-endian LE header")

    def word(offset):
        return struct.unpack_from("<I", h, offset)[0]

    page, count, last, start = map(word, (40, 20, 44, 128))
    nobj, entry_obj = word(68), word(24)
    if not (page and count and last <= page and 1 <= entry_obj <= nobj <= 32):
        raise ValueError("unsupported LE layout")
    end_data = start + (count - 1) * page + (last or page)
    if end_data > len(raw) or start < header:
        raise ValueError("last page mismatch")
    if (word(64) + nobj * 24 > word(72) or word(72) + count * 4 > word(104)
            or word(104) + (count + 1) * 4 > word(108)
            or not word(108) <= word(112) <= start - header):
        raise ValueError("invalid LE table extents")
    for i in range(count):
        if word(word(72) + 4 * i).to_bytes(4, "little") != (i + 1).to_bytes(3, "big") + b"\0":
            raise ValueError("non-contiguous or flagged page")
    objects = []
    owners = []
    for i in range(nobj):
        size, base, flags, first, pages, _ = struct.unpack_from("<6I", h, word(64) + i * 24)
        if pages and (first != len(owners) + 1 or first + pages - 1 > count):
            raise ValueError("object page gap")
        if not size or base + size > 1 << 32 or any(
            base < o.base + o.size and o.base < base + size for o in objects
        ):
            raise ValueError("invalid or overlapping LE objects")
        pos = start + (first - 1) * page
        data = bytearray(raw[pos:min(end_data, pos + min(size, pages * page))]) if pages else bytearray()
        obj = Object(size, base, flags, first, pages, data)
        owners.extend([obj] * pages)
        objects.append(obj)
    if len(owners) != count:
        raise ValueError("unclaimed pages")

    offsets = struct.unpack_from(f"<{count + 1}I", h, word(104))
    records = h[word(108):word(112)]
    if offsets[0] or offsets[-1] != len(records) or any(a > b for a, b in zip(offsets, offsets[1:])):
        raise ValueError("fixup extent")
    reloc = {}
    kinds = Counter()
    for i, obj in enumerate(owners):
        p, end = offsets[i:i + 2]
        while p < end:
            if p + 7 > end:
                raise ValueError("short fixup")
            kind, flags, source, index = struct.unpack_from("<BBhB", records, p)
            if flags not in (0, 16) or not 1 <= index <= nobj or (flags and p + 9 > end):
                raise ValueError("unsupported target")
            delta = struct.unpack_from("<I" if flags else "<H", records, p + 5)[0]
            p += 9 if flags else 7
            at = (i + 1 - obj.first) * page + source
            target = objects[index - 1]
            linear = (target.base + delta) & 0xFFFFFFFF
            if kind == 7:
                patch = struct.pack("<I", linear)
            elif kind in (5, 0x13) and not target.flags & 0x2000 and delta <= 0xffff:
                patch = struct.pack("<H", delta)
            else:
                raise ValueError(f"unsupported fixup {kind:#x}")
            if at < 0 or at + len(patch) > len(obj.data):
                raise ValueError("fixup out of bounds")
            ea = obj.base + at
            if reloc.setdefault(ea, linear) != linear:
                raise ValueError("conflicting repeated fixup")
            obj.data[at:at + len(patch)] = patch
            kinds[kind] += 1
        if p != end:
            raise ValueError("fixup page boundary")
    if inventory is not None and (kinds, len(reloc)) != inventory:
        raise ValueError("unexpected relocation inventory")
    entry = objects[entry_obj - 1]
    if word(28) >= len(entry.data):
        raise ValueError("entry outside initialized bytes")
    return objects, entry.base + word(28), reloc


def carrier(objects, entry) -> bytearray:
    """Pack relocated LE objects into an ELF32 PT_LOAD carrier for IDA/objdump."""
    buf = bytearray(4096)
    struct.pack_into(
        "<16sHHIIIIIHHHHHH", buf, 0, b"\x7fELF\1\1\1", 2, 3, 1,
        entry, 52, 0, 0, 52, 32, len(objects), 0, 0, 0,
    )
    for i, obj in enumerate(objects):
        flags = 4 | (obj.flags & 2) | ((obj.flags & 4) >> 2)
        struct.pack_into(
            "<8I", buf, 52 + 32 * i, 1, len(buf), obj.base, obj.base,
            len(obj.data), obj.size, flags, 4096,
        )
        buf.extend(obj.data)
        buf.extend(bytes(-len(buf) % 4096))
    return buf
