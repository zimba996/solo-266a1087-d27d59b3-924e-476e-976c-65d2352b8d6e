"""VFAT long file name (LFN, attribute ``0x0F``) support.

This module implements the on-disk VFAT layout used by FAT16 volumes:

* a long name is stored as UTF-16LE code units, split into chunks of 13 units
  per 32-byte ``0x0F`` directory slot;
* the slots are written in *reverse logical order* physically: the slot holding
  the first 13 characters carries sequence byte ``0x40 | n`` (``n`` = number of
  LFN slots), the next one ``n-1``, ..., the slot holding the tail carries
  ``1``; the ordinary 8.3 entry immediately follows the chain;
* every LFN slot carries the additive checksum of the companion 11-byte
  8.3 name field (at offset 13);
* a name that is not a pure upper-case 8.3 name gets an LFN chain plus a
  unique 8.3 alias (``STEM~n.EXT`` style).

Everything here is pure Python and bounded by the (small) directory metadata:
the longest legal name is 255 UTF-16 code units -> at most 20 LFN slots.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from .errors import DirectoryError, NameError
from .geometry import DIR_ENTRY_SIZE

# ---------------------------------------------------------------------------
# LFN slot layout (32 bytes)
# ---------------------------------------------------------------------------
LFN_ATTR = 0x0F
LFN_ORD = 0                  # sequence number + 0x40 leader flag
LFN_NAME1 = 1                # 5 UTF-16 units, bytes 1..10
LFN_ATTR_OFF = 11            # == 0x0F
LFN_TYPE_OFF = 12            # LFN "type", always 0x00
LFN_CHECKSUM_OFF = 13        # checksum of the 11-byte short name field
LFN_RES1_OFF = 14           # 2 reserved bytes, must be zero
LFN_NAME2 = 16              # 6 UTF-16 units, bytes 16..27
LFN_NAME3 = 28              # 2 UTF-16 units, bytes 28..31

LFN_CHARS_PER_SLOT = 13
LFN_MAX_SLOTS = 20
LFN_MAX_CODE_UNITS = 255
LFN_LEADER_FLAG = 0x40
LFN_DELETED = 0xE5

# Exact 32-byte layout (the three UTF-16 regions hold 5 + 6 + 2 = 13 units):
#   0      sequence number (low 5 bits order, 0x40 = leader flag)
#   1..10  name units 1..5   (5 H)
#   11     attribute 0x0F
#   12     type (must be 0)
#   13     short-name checksum
#   14..15 reserved (must be 0)
#   16..27 name units 6..11  (6 H)
#   28..31 name units 12..13 (2 H, overlaps the short entry's size field)

# Characters forbidden in VFAT long names (Microsoft VFAT rules).
LFN_FORBIDDEN_CHARS = set('"*/:<>?\\|')
# Control characters (0x00..0x1F) are forbidden as well.

# Characters that may survive into a generated 8.3 alias stem/extension.
SHORT_SAFE_CHARS = set(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~"
)


@dataclass
class LfnChain:
    """A validated LFN chain attached to one 8.3 directory entry."""

    long_name: str
    checksum: int
    offsets: list[int] = field(default_factory=list)   # physical slot offsets
    slot_count: int = 0

    @property
    def lfn_offsets(self) -> list[int]:
        return list(self.offsets)


@dataclass
class NamePlan:
    """Result of planning how a user-supplied component is stored."""

    requested: str
    long_name: str | None            # None when a plain upper-case 8.3 slot is enough
    short_name: str                  # decoded 8.3 display name, e.g. MYLON~1.TXT
    short_field: bytes               # exact 11 on-disk bytes
    lfn_slots: list[bytes]           # encoded 32-byte LFN slots (physical order)

    @property
    def group_size(self) -> int:
        """Total number of contiguous directory slots (LFN chain + short)."""
        return len(self.lfn_slots) + 1


# ---------------------------------------------------------------------------
# Checksum
# ---------------------------------------------------------------------------
def lfn_checksum(name11: bytes) -> int:
    """Additive rotate-xor checksum of the 11-byte 8.3 name field."""
    checksum = 0
    for byte in name11[:11]:
        checksum = (((checksum & 1) << 7) | (checksum >> 1)) & 0xFF
        checksum = (checksum + byte) & 0xFF
    return checksum


# ---------------------------------------------------------------------------
# Validation of user supplied / decoded long names
# ---------------------------------------------------------------------------
def validate_long_name(name: str, offset: int | None = None) -> None:
    """Validate a prospective or decoded VFAT long name.

    Raises :class:`NameError` (API writes) or :class:`DirectoryError`
    (imported disk with an illegal name) depending on ``kind`` via the
    caller; this helper raises :class:`NameError` with an optional offset.
    """
    if not name:
        raise NameError("file name must not be empty")
    units = name.encode("utf-16-le")
    if len(units) // 2 > LFN_MAX_CODE_UNITS:
        raise NameError(
            f"long name {name!r} exceeds {LFN_MAX_CODE_UNITS} UTF-16 code units",
            offset=offset,
        )
    for ch in name:
        code = ord(ch)
        if code < 0x20:
            raise NameError(
                f"control character U+{code:04X} is not legal in a file name",
                offset=offset,
            )
        if ch in LFN_FORBIDDEN_CHARS:
            raise NameError(
                f"character {ch!r} is forbidden in a VFAT file name",
                offset=offset,
            )
    if name[-1] in (".", " "):
        raise NameError(
            "VFAT file names must not end with a dot or a space",
            offset=offset,
        )


def _utf16_units_to_str(units: list[int], offset: int) -> str:
    """Decode UTF-16 code units, rejecting lone surrogates."""
    out: list[int] = []
    i = 0
    while i < len(units):
        u = units[i]
        if 0xD800 <= u <= 0xDBFF:
            if i + 1 >= len(units) or not (0xDC00 <= units[i + 1] <= 0xDFFF):
                raise DirectoryError(
                    "LFN contains an unpaired high surrogate in UTF-16 data",
                    offset=offset,
                )
            out.append(0x10000 + ((u - 0xD800) << 10) + (units[i + 1] - 0xDC00))
            i += 2
            continue
        if 0xDC00 <= u <= 0xDFFF:
            raise DirectoryError(
                "LFN contains an unpaired low surrogate in UTF-16 data",
                offset=offset,
            )
        out.append(u)
        i += 1
    try:
        return "".join(chr(c) for c in out)
    except ValueError as exc:  # pragma: no cover - defensive
        raise DirectoryError(f"invalid UTF-16 long name: {exc}", offset=offset)


def _unpack_slot_units(raw: bytes) -> list[int]:
    units = list(struct.unpack_from("<5H", raw, LFN_NAME1))
    units.extend(struct.unpack_from("<6H", raw, LFN_NAME2))
    units.extend(struct.unpack_from("<2H", raw, LFN_NAME3))
    return units  # exactly 13


def validate_lfn_run(
    run: list[tuple[bytes, int]],
    short_raw: bytes,
    short_offset: int,
) -> LfnChain:
    """Validate a maximal run of consecutive live ``0x0F`` slots.

    ``run`` is in physical directory order. The run must be immediately
    followed by the companion short entry (``short_raw``/``short_offset``).
    Returns the decoded :class:`LfnChain`. Every problem carries an absolute
    image ``offset`` (never a bare message) so the API can report 422 with
    the exact location.
    """
    n = len(run)
    if not 1 <= n <= LFN_MAX_SLOTS:
        raise DirectoryError(
            f"LFN chain has {n} slots, outside 1..{LFN_MAX_SLOTS}",
            offset=run[0][1],
        )
    short_field = short_raw[:11]
    expected_checksum = lfn_checksum(short_field)
    chunks: dict[int, list[int]] = {}

    for p, (raw, off) in enumerate(run):
        ord_byte = raw[LFN_ORD]
        seq = ord_byte & 0x1F
        if ord_byte & 0x80 or seq < 1 or seq > LFN_MAX_SLOTS:
            raise DirectoryError(
                f"invalid LFN sequence byte 0x{ord_byte:02X} at slot order "
                f"position {p}",
                offset=off + LFN_ORD,
            )
        if p == 0:
            expected_leader = LFN_LEADER_FLAG | n
            if ord_byte != expected_leader:
                raise DirectoryError(
                    "LFN chain leader sequence byte must be "
                    f"0x{expected_leader:02X} (0x40|{n}), got 0x{ord_byte:02X}",
                    offset=off + LFN_ORD,
                )
        elif ord_byte != n - p:
            raise DirectoryError(
                f"LFN sequence out of order at physical slot {p}: expected "
                f"sequence {n - p}, got {seq}",
                offset=off + LFN_ORD,
            )
        if raw[LFN_ATTR_OFF] != LFN_ATTR:
            raise DirectoryError(
                "LFN slot attribute is not 0x0F", offset=off + LFN_ATTR_OFF,
            )
        if raw[LFN_TYPE_OFF] != 0x00:
            raise DirectoryError(
                f"LFN type field must be 0x00, got 0x{raw[LFN_TYPE_OFF]:02X}",
                offset=off + LFN_TYPE_OFF,
            )
        if raw[LFN_RES1_OFF:LFN_RES1_OFF + 2] != b"\x00\x00":
            raise DirectoryError(
                "LFN reserved field at offset 14 is non-zero",
                offset=off + LFN_RES1_OFF,
            )
        checksum = raw[LFN_CHECKSUM_OFF]
        if checksum != expected_checksum:
            raise DirectoryError(
                f"LFN checksum 0x{checksum:02X} does not match short name "
                f"{short_field!r} checksum 0x{expected_checksum:02X}",
                offset=off + LFN_CHECKSUM_OFF,
            )
        chunks[n - seq] = _unpack_slot_units(raw)

    stream: list[int] = []
    for k in range(n):
        chunk = chunks.get(k)
        if chunk is None:
            raise DirectoryError(
                f"LFN chain is missing sequence chunk {k + 1}",
                offset=run[0][1],
            )
        stream.extend(chunk)

    # The logical stream is <name units> U+0000 <U+FFFF padding...>.
    nul_index: int | None = None
    for idx, unit in enumerate(stream):
        if unit == 0x0000:
            nul_index = idx
            break
    if nul_index is None:
        raise DirectoryError(
            "LFN data has no NUL terminator (name truncated or bad padding)",
            offset=run[-1][1] + LFN_NAME3,
        )
    name_units = stream[:nul_index]
    padding = stream[nul_index + 1:]
    if any(unit != 0xFFFF for unit in padding):
        bad_pos = nul_index + 1 + next(
            i for i, u in enumerate(padding) if u != 0xFFFF
        )
        # Each code unit is two bytes inside the concatenated slot regions;
        # report the absolute byte offset of the first bad padding unit by
        # walking the physical slots is unnecessary: the chain start plus a
        # conservative slot/region mapping is computed below.
        raise DirectoryError(
            "LFN padding after the NUL terminator must be 0xFFFF",
            offset=_unit_stream_offset(run, bad_pos),
        )
    if any(u == 0x0000 for u in name_units):  # pragma: no cover - by scan above
        raise DirectoryError("embedded NUL in LFN name", offset=run[0][1])

    long_name = _utf16_units_to_str(name_units, run[0][1])
    # Imported disks must obey the same VFAT naming rules as API writes.
    try:
        validate_long_name(long_name, offset=run[0][1])
    except NameError as exc:
        raise DirectoryError(str(exc), offset=exc.offset or run[0][1]) from exc

    return LfnChain(
        long_name=long_name,
        checksum=expected_checksum,
        offsets=[off for _raw, off in run],
        slot_count=n,
    )


def _unit_stream_offset(run: list[tuple[bytes, int]], stream_index: int) -> int:
    """Map a code-unit index in the concatenated 13-unit stream to an offset.

    The 13 units of a slot live at three disjoint byte regions
    (offsets 1..10, 16..27, 28..31); this mirrors :func:`_unpack_slot_units`.
    """
    per_slot = LFN_CHARS_PER_SLOT
    slot_index = stream_index // per_slot
    within = stream_index % per_slot
    slot_off = run[min(slot_index, len(run) - 1)][1]
    if within < 5:
        return slot_off + LFN_NAME1 + within * 2
    if within < 11:
        return slot_off + LFN_NAME2 + (within - 5) * 2
    return slot_off + LFN_NAME3 + (within - 11) * 2


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------
def encode_lfn_chain(long_name: str, short_field: bytes) -> list[bytes]:
    """Encode ``long_name`` into physical-order 32-byte LFN slots.

    The returned list is ordered exactly as the slots must appear on disk:
    the leader slot (first 13 characters, sequence ``0x40|n``) first and the
    tail slot (sequence ``1``) last, immediately before the short entry.
    """
    validate_long_name(long_name)
    raw_units = long_name.encode("utf-16-le")
    units = list(struct.unpack(f"<{len(raw_units) // 2}H", raw_units))
    units.append(0x0000)  # NUL terminator
    while len(units) % LFN_CHARS_PER_SLOT != 0:
        units.append(0xFFFF)  # pad the final slot
    n = len(units) // LFN_CHARS_PER_SLOT
    if n > LFN_MAX_SLOTS:  # pragma: no cover - guarded by length check
        raise NameError("LFN chain too long")
    checksum = lfn_checksum(short_field)
    slots: list[bytes] = []
    for k in range(n):
        chunk = units[k * LFN_CHARS_PER_SLOT:(k + 1) * LFN_CHARS_PER_SLOT]
        ordinal = n - k
        ord_byte = ordinal | (LFN_LEADER_FLAG if k == 0 else 0)
        raw = bytearray(DIR_ENTRY_SIZE)
        raw[LFN_ORD] = ord_byte
        struct.pack_into("<5H", raw, LFN_NAME1, *chunk[0:5])
        raw[LFN_ATTR_OFF] = LFN_ATTR
        raw[LFN_TYPE_OFF] = 0x00
        raw[LFN_CHECKSUM_OFF] = checksum
        # LFN_RES1_OFF (14..15) stays zero
        struct.pack_into("<6H", raw, LFN_NAME2, *chunk[5:11])
        # bytes 28..31 hold the final two UTF-16 units
        struct.pack_into("<2H", raw, LFN_NAME3, *chunk[11:13])
        slots.append(bytes(raw))
    return slots


# ---------------------------------------------------------------------------
# 8.3 classification and unique short alias generation
# ---------------------------------------------------------------------------
def is_pure_upper_83(name: str) -> bool:
    """True when ``name`` is a legal single-slot, all-upper-case 8.3 name.

    Such new items are written as a bare 8.3 directory entry with no LFN
    chain, preserving the original service behaviour.
    """
    if not name or any(ord(ch) > 127 for ch in name):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    if name in (".", ".."):
        return False
    parts = name.split(".")
    if len(parts) > 2:
        return False
    if len(parts) == 2:
        base, ext = parts
    else:
        base, ext = parts[0], ""
    if not base or len(base) > 8 or len(ext) > 3:
        return False
    allowed = set(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~ "
    )
    # The dot is a separator, not an on-disk name character.
    for ch in base + ext:
        if ch not in allowed:
            return False
        if "a" <= ch <= "z":
            return False  # any lower-case letter forces an LFN entry
    return True


def _clean_short_part(text: str, limit: int) -> str:
    out = []
    for ch in text.upper():
        if ch in SHORT_SAFE_CHARS:
            out.append(ch)
    return "".join(out)[:limit]


def generate_short_name(long_name: str, used_keys: set[str]) -> str:
    """Generate a unique Windows-style 8.3 alias for ``long_name``.

    ``used_keys`` is the case-folded set of every name already occupying the
    directory namespace (both long names and short aliases).
    """
    if "." in long_name:
        base_raw, ext_raw = long_name.rsplit(".", 1)
    else:
        base_raw, ext_raw = long_name, ""
    stem = _clean_short_part(base_raw, 8)
    if not stem:
        stem = "LFN"
    ext = _clean_short_part(ext_raw, 3)

    n = 1
    while True:
        suffix = f"~{n}"
        base_budget = 8 - len(suffix)
        stem_part = stem[: max(1, base_budget)]
        short_base = stem_part + suffix
        candidate = short_base + (("." + ext) if ext else "")
        # The on-disk 11-byte field must be representable; lengths above are
        # constructed to fit, but guard anyway.
        if len(short_base) <= 8 and (not ext or len(ext) <= 3):
            key = candidate.casefold()
            if key not in used_keys:
                return candidate
        n += 1
        if n > 1_000_000:  # pragma: no cover - impossible with real directories
            raise NameError("could not allocate a unique short name")


def plan_name(requested: str, namespace_keys: set[str]) -> NamePlan:
    """Build the on-disk representation plan for a new directory component.

    ``namespace_keys`` must contain the case-folded names already present in
    the target directory (long and short). The requested name itself is not
    expected to collide; callers resolve existing entries first.

    Three cases:

    1. pure upper-case legal 8.3 -> one short slot, no LFN;
    2. otherwise but the upper-case fold is a legal 8.3 field (e.g.
       ``Readme.TXT``) -> an LFN chain preserving the exact case plus the
       folded 8.3 short name (classic VFAT case-only behaviour);
    3. any other legal name -> reverse UTF-16LE ``0x0F`` chain plus a unique
       ``STEM~n.EXT`` short alias.
    """
    from .geometry import decode_name, encode_name

    if is_pure_upper_83(requested):
        field = encode_name(requested)
        return NamePlan(
            requested=requested,
            long_name=None,
            short_name=decode_name(field),
            short_field=field,
            lfn_slots=[],
        )

    # Case-only / small deviations that still fold into a legal 8.3 field.
    folded = requested.upper()
    try:
        folded_field = encode_name(folded)
    except NameError:
        folded_field = None
    except UnicodeEncodeError:
        folded_field = None
    if folded_field is not None:
        folded_short = decode_name(folded_field)
        if namespace_key(folded_short) not in namespace_keys:
            slots = encode_lfn_chain(requested, folded_field)
            return NamePlan(
                requested=requested,
                long_name=requested,
                short_name=folded_short,
                short_field=folded_field,
                lfn_slots=slots,
            )

    validate_long_name(requested)
    short_name = generate_short_name(requested, namespace_keys)
    field = encode_name(short_name)
    slots = encode_lfn_chain(requested, field)
    return NamePlan(
        requested=requested,
        long_name=requested,
        short_name=decode_name(field),
        short_field=field,
        lfn_slots=slots,
    )


def namespace_key(name: str) -> str:
    """Case-insensitive namespace key shared by long and short names."""
    return name.casefold()
