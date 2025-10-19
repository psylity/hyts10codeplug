from construct import (Adapter, ConstructError, Byte, Bytes, Pointer, Struct, Container,
                       Construct, SizeofError, ExprAdapter)
from decimal import Decimal, ROUND_HALF_UP
from enum import IntEnum


def FreqMHz(subcon):
    return ExprAdapter(
        subcon,
        decoder=lambda v, ctx: float(Decimal(v) / Decimal(100_000)),
        encoder=lambda mhz, ctx: int(Decimal(str(mhz)).scaleb(5).to_integral_value(rounding=ROUND_HALF_UP)),
    )


class ChannelRing(Construct):
    def __init__(self, entry, *, bias: int, max_entries: int = 512):
        super().__init__()
        self.entry = entry
        self.bias = int(bias)
        self.max_entries = int(max_entries)

    def _entry_size(self):
        try:
            return self.entry.sizeof()
        except SizeofError:
            return 0x14

    def _parse(self, stream, context, path):
        start = stream.tell()
        off = start
        seen = set()
        out = []
        for _ in range(self.max_entries):
            if off in seen:
                break
            seen.add(off)

            stream.seek(off)
            obj = self.entry._parsereport(stream, context, path)
            obj._file_offset = off
            out.append(obj)

            nxt = obj.next
            if nxt in (0x0000, 0xFFFF):
                break
            off = nxt + self.bias
            if off == start:
                break
        return out

    def _build(self, obj, stream, context, path):
        try:
            items = list(obj)
        except TypeError:
            raise ConstructError("ChannelRing expects a sequence for build()")

        n = len(items)
        if n == 0:
            return obj

        start = stream.tell()
        esz = self._entry_size()
        bias = self.bias

        offs = [start + i * esz for i in range(n)]
        for i, src in enumerate(items):
            prev_abs = offs[(i - 1) % n]
            next_abs = offs[(i + 1) % n]
            if isinstance(src, Container):
                data = Container(src)  # копия
            else:
                data = Container(src)

            data.prev = (prev_abs - bias) & 0xFFFF
            data.next = (next_abs - bias) & 0xFFFF

            if "padding" not in data:
                data.padding = 0xFFFFFFFF

            stream.seek(offs[i])
            self.entry._build(data, stream, context, path)

        return obj



class MaskedBits(Adapter):
    def __init__(self, subcon, mask: int, *, key: str = "value",
                 enum: type[IntEnum] | None = None,
                 allow: set[int] | None = None):
        super().__init__(subcon)
        if not (1 <= mask <= 0xFF):
            raise ValueError("mask must be 1..0xFF")
        self.mask = mask & 0xFF
        shift = 0
        m = self.mask
        while (m & 1) == 0:
            m >>= 1
            shift += 1
        self.shift = shift
        self.width = self.mask.bit_count()
        self.max_val = (1 << self.width) - 1
        self.key = key
        self.enum = enum
        self.allow = allow

    def _normalize_in(self, v):
        if self.enum:
            if isinstance(v, self.enum):
                return int(v)
            if isinstance(v, str):
                try:
                    return int(self.enum[v])
                except KeyError as e:
                    raise ConstructError(f"unknown {self.key} name: {v!r}") from e
        if isinstance(v, int):
            return v
        raise ConstructError(f"{self.key} is required (int/str/IntEnum)")

    def _decode(self, obj, ctx, path):
        raw = int(obj) & 0xFF
        val = (raw & self.mask) >> self.shift
        if self.enum:
            try:
                val_out = self.enum(val)
            except ValueError:
                val_out = None
        else:
            val_out = val
        return {"raw": raw, self.key: val_out}

    def _encode(self, obj, ctx, path):
        if isinstance(obj, dict):
            raw = int(obj.get("raw", 0)) & 0xFF
            v = obj.get(self.key, None)
        else:
            raw = 0
            v = obj

        val = self._normalize_in(v)
        if not (0 <= val <= self.max_val):
            raise ConstructError(f"{self.key}={val} doesn't fit in {self.width} bits (mask 0x{self.mask:02X})")
        if self.allow is not None and val not in self.allow:
            raise ConstructError(f"{self.key}={val} not in allowed {sorted(self.allow)}")

        return (raw & ~self.mask) | ((val << self.shift) & self.mask)


class PasswordStringAdapter(Adapter):
    def _decode(self, obj, ctx, path):
        raw = bytes(obj)
        if raw == b"\xFF" * 8:
            return None
        s = raw.split(b"\x00", 1)[0]
        return s.decode("ascii", errors="strict")

    def _encode(self, obj, ctx, path):
        if obj is None or obj == "":
            return b"\xFF" * 8
        b = str(obj).encode("ascii", errors="strict")
        if len(b) > 8:
            raise ConstructError("string too long for 8-byte field (max 8 chars)")
        return b + b"\x00" + b"\x00" * (8 - 1 - len(b))


PasswordString = PasswordStringAdapter(Bytes(8))


class BcdLE4(Adapter):
    def _decode(self, obj, ctx, path):
        b = obj[::-1]
        for x in b:
            if ((x >> 4) & 0xF) > 9 or (x & 0xF) > 9:
                raise ValueError("non-bcd")
        v = 0
        for x in b:
            v = v * 100 + ((x >> 4) & 0xF) * 10 + (x & 0xF)
        return v

    def _encode(self, obj, ctx, path):
        s = f"{int(obj):08d}"[-8:]
        d = [int(c) for c in s]
        out = bytearray(4)
        for i in range(4):
            out[3 - i] = ((d[i * 2] & 0xF) << 4) | (d[i * 2 + 1] & 0xF)
        return bytes(out)


class ToneSquelch(Adapter):
    def _decode(self, obj, ctx, path):
        if obj == 0x329E:
            return {"kind": "none", "raw": obj}
        top = (obj >> 12) & 0xF
        if top in (0xB, 0xF):
            code = obj & 0x0FFF
            return {"kind": "dcs_invert" if top == 0xF else "dcs", "code": code,
                    "code_octal": format(code, "o").zfill(3), "raw": obj}
        tenths = obj & 0x0FFF
        return {"kind": "ctcss", "freq_hz": tenths / 10.0, "hi_nibble": top, "raw": obj}

    def _encode(self, obj, ctx, path):
        k = obj["kind"]
        if k == "none": return 0x329E
        if k in ("dcs", "dcs_invert"):
            code = int(str(obj.get("code_octal", obj["code"])), 8) & 0x0FFF
            top = 0xB if k == "dcs" else 0xF
            return (top << 12) | code
        tenths = int(round(float(obj["freq_hz"]) * 10)) & 0x0FFF
        top = int(obj.get("hi_nibble", 0x7)) & 0xF
        return (top << 12) | tenths

