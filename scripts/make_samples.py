"""Generate the shipped valid (fragmented) and corrupted FAT16 sample images.

Run with:  python -m scripts.make_samples [output_dir]

The samples are deterministic so SHA-256 based tests can pin them.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys

# Allow `python3 -I scripts/make_samples.py` from any working directory.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16 import geometry as G
from app.fat16 import lfn as LFN
from app.fat16.builder import ImageBuilder
from app.fat16.errors import FatError
from app.fat16.geometry import (
    BOOT_SIGNATURE_OFF,
    BPB_BYTES_PER_SEC,
    BPB_NUM_FATS,
    DIR_ATTR,
    DIR_FILE_SIZE,
    DIR_FST_CLUS_HI,
    DIR_FST_CLUS_LO,
    DIR_NAME,
    DIR_ENTRY_SIZE,
    FAT_BAD,
    FAT_EOC,
    FAT_FREE,
    FIRST_DATA_CLUSTER,
)
from app.fat16.parser import parse_image

# 8 MiB image: 512-byte sectors, 2 sectors/cluster -> 1 KiB clusters, 6539
# data clusters which is a genuine FAT16 volume (> 4085, <= 65524).
TOTAL_SECTORS = 16384
BPS = 512
SPC = 2


def _payload(seed: str, size: int) -> bytes:
    """Deterministic non-trivial payload."""
    out = bytearray()
    counter = 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{counter}".encode()).digest())
        counter += 1
    return bytes(out[:size])


def build_fragmented_valid() -> bytes:
    """A legal but heavily fragmented disk.

    Layout strategy: interleave large filler files with the real files across
    the whole data region, then delete every filler. The surviving real files
    (plus a deliberately fragmented one) split the free space into many large
    but non-contiguous holes, so the largest contiguous free run is far smaller
    than the total free cluster count.
    """
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
    # eight large fillers (~850 clusters each) separate the surviving entries.
    # The very last thing allocated is a real file, so deleting the fillers
    # cannot leave one giant free run at the end of the data region.
    hole = 850

    def filler(n: int) -> None:
        b.add_file(
            f"FILLER{n} TXT".encode(), _payload(f"filler{n}", b.bpc * hole),
        )

    filler(1)
    b.add_file(b"REAL1   TXT", _payload("real1", b.bpc * 6 + 137))
    filler(2)
    b.add_file(b"REAL2   BIN", _payload("real2", b.bpc * 5 + 901))
    filler(3)
    b.add_file(b"REAL3   DAT", _payload("real3", b.bpc * 3 + 17))
    filler(4)

    sub = b.add_directory(b"SUBDIR     ")
    b.add_file(b"INSIDE  TXT", _payload("inside", b.bpc * 4 + 55),
               parent_head=sub)
    b.add_file(b"EMPTY   TXT", b"", parent_head=sub)
    filler(5)
    b.add_file(b"REAL4   LOG", _payload("real4", b.bpc * 7 + 3))
    filler(6)
    b.add_file(b"REAL5   CFG", _payload("real5", b.bpc * 2 + 77))
    filler(7)
    b.add_file(b"REAL6   KEY", _payload("real6", b.bpc * 3 + 251))
    filler(8)

    # deliberately fragmented extra file: individual free clusters spread
    # across separate holes left by the filler files. Allocate it LAST so it
    # also caps the tail of the data region.
    frag_chain = b.allocate_spaced(8)
    frag_head = frag_chain[0]
    frag_size = b.bpc * 7 + 333  # -> exactly 8 clusters
    b._write_chain_data(frag_chain, _payload("frag", frag_size))
    b.root_listing.append({
        "name": b"FRAGMENTDAT", "attr": 0x20, "head": frag_head,
        "size": frag_size,
    })

    # delete fillers -> many interleaved free holes fragment the free space
    for i in range(1, 9):
        name = f"FILLER{i} TXT".encode()
        item = b.remove_listing(name)
        b.free_chain(item["head"])

    image = b.build()
    # prove it is valid and genuinely fragmented
    from io import BytesIO
    parsed = parse_image(BytesIO(image), len(image))
    runs = _free_runs(parsed)
    assert len(runs) >= 6, f"expected fragmented free space, got runs {runs}"
    stats = parsed.stats()
    assert stats["largest_contiguous_free"] * 2 <= stats["free_clusters"], (
        "largest contiguous free run should be at most half of all free "
        f"clusters: {stats}"
    )
    # the fragmented file really spans non-adjacent clusters
    frag_entry = parsed.resolve(["FRAGMENT.DAT"])
    frag_chain_check = parsed.chain_of(frag_entry.first_cluster)
    gaps = sum(
        1 for a, c in zip(frag_chain_check, frag_chain_check[1:])
        if c != a + 1
    )
    assert gaps >= 1, "FRAGMENT.DAT must contain a non-contiguous jump"
    return image


def _chain_of(fat, head, max_cluster):
    out = []
    cur = head
    seen = set()
    while FIRST_DATA_CLUSTER <= cur <= max_cluster and cur not in seen:
        seen.add(cur)
        out.append(cur)
        nxt = fat[cur]
        if nxt >= FAT_EOC:
            break
        cur = nxt
    return out


def _free_runs(parsed):
    runs, run = [], 0
    for c in range(FIRST_DATA_CLUSTER, parsed.geo.max_cluster + 1):
        if parsed.fat[c] == FAT_FREE:
            run += 1
        else:
            if run:
                runs.append(run)
            run = 0
    if run:
        runs.append(run)
    return runs


def build_small_valid() -> bytes:
    """A compact, mostly clean disk for round-trip and CRUD tests."""
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC, volume_label="SMALLDISK")
    b.add_file(b"README  TXT", b"hello FAT16 world\n" * 100)
    d = b.add_directory(b"DOCS       ")
    b.add_file(b"SPEC    TXT", _payload("spec", b.bpc * 2 + 11),
               parent_head=d)
    b.add_file(b"ZERO    DAT", b"")
    image = b.build()
    from io import BytesIO
    parse_image(BytesIO(image), len(image))
    return image


# ---------------------------------------------------------------------------
# Corruption samples
# ---------------------------------------------------------------------------
def _base_valid() -> tuple[ImageBuilder, bytes]:
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
    b.add_file(b"ALPHA   TXT", _payload("alpha", b.bpc * 2 + 50))
    d = b.add_directory(b"DIR1       ")
    b.add_file(b"BETA    BIN", _payload("beta", b.bpc + 7), parent_head=d)
    return b, b.build()


def sample_bad_signature() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    struct.pack_into("<H", image, BOOT_SIGNATURE_OFF, 0x0000)
    return bytes(image)


def sample_bad_bpb() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    struct.pack_into("<H", image, BPB_BYTES_PER_SEC, 1000)  # not a power of two
    return bytes(image)


def sample_truncated() -> bytes:
    b, image = _base_valid()
    return image[: len(image) - 513]


def sample_fat_mismatch() -> bytes:
    b, image = _base_valid()
    image = bytearray(image)
    geo = G.Geometry(bytes(image[:512]))
    # flip one byte in the second FAT only
    off = geo.fat_start_byte + geo.fat_byte_size + 10
    image[off] ^= 0xFF
    return bytes(image)


def sample_chain_loop() -> bytes:
    b, _ = _base_valid()
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    # make the last cluster point back at the first -> loop
    b.set_fat(chain[-1], head)
    return b.build()


def sample_directory_cycle() -> bytes:
    b, _ = _base_valid()
    dir_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    root_off = (b.reserved + b.num_fats * b.fat_sectors) * b.bps
    # slot 0 = volume label, slot 1 = ALPHA.TXT, slot 2 = DIR1
    dup_slot = root_off + 3 * DIR_ENTRY_SIZE
    src_slot = root_off + 2 * DIR_ENTRY_SIZE
    # duplicate the DIR1 entry under a second name: the same directory cluster
    # becomes reachable from two parents, which is a directory graph cycle
    image[dup_slot:dup_slot + DIR_ENTRY_SIZE] = image[
        src_slot:src_slot + DIR_ENTRY_SIZE
    ]
    image[dup_slot + DIR_NAME:dup_slot + DIR_NAME + 11] = b"DIR2       "
    return bytes(image)


def sample_bad_cluster_ref() -> bytes:
    b, _ = _base_valid()
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    # chain points beyond the data region
    b.set_fat(chain[-1], b.max_cluster + 50)
    return b.build()


def sample_cross_linked() -> bytes:
    b, _ = _base_valid()
    head_a = b.root_listing[0]["head"]
    d_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    # repoint B's directory entry at an interior cluster of A's chain while
    # leaving B's original chain allocated. The FAT stays structurally valid;
    # the ownership scan rejects it because one cluster has two owners and
    # B's old clusters become unreferenced.
    chain_a = _chain_of(b.fat, head_a, b.max_cluster)
    shared = chain_a[1]
    entry_off = _entry_offset(b, d_head, 0)
    struct.pack_into("<H", image, entry_off + DIR_FST_CLUS_LO, shared)
    struct.pack_into("<I", image, entry_off + DIR_FILE_SIZE, b.bpc)
    return bytes(image)


def _entry_offset(builder: ImageBuilder, dir_head: int, index: int) -> int:
    # offset of the index-th non-dot entry inside a one-cluster subdirectory
    return (
        builder.cluster_offset(dir_head)
        + (2 + index) * DIR_ENTRY_SIZE
    )


def sample_orphan() -> bytes:
    b, _ = _base_valid()
    # allocate a cluster and give it an EOC marker but no directory entry
    free_cluster = next(
        c for c in range(FIRST_DATA_CLUSTER, b.max_cluster + 1)
        if b.fat[c] == FAT_FREE
    )
    b.set_fat(free_cluster, FAT_EOC)
    return b.build()


def sample_dotdot_wrong() -> bytes:
    b, _ = _base_valid()
    dir_head = next(iter(b.dir_listings))
    image = bytearray(b.build())
    # ".." entry (second slot) first cluster -> cluster 99 instead of 0 (root)
    off = b.cluster_offset(dir_head) + DIR_ENTRY_SIZE + DIR_FST_CLUS_LO
    struct.pack_into("<H", image, off, 99)
    return bytes(image)


def sample_length_mismatch() -> bytes:
    b, _ = _base_valid()
    entry = b.root_listing[0]
    image = bytearray(b.build())
    # claim a much larger size than the chain can hold
    off = _root_entry_offset(b, 0) + DIR_FILE_SIZE
    struct.pack_into("<I", image, off, entry["size"] + b.bpc * 10)
    return bytes(image)


def _root_entry_offset(builder: ImageBuilder, index: int) -> int:
    root_off = (
        builder.reserved + builder.num_fats * builder.fat_sectors
    ) * builder.bps
    # slot 0 is the volume label
    return root_off + (1 + index) * DIR_ENTRY_SIZE


def sample_bad_marker() -> bytes:
    b, _ = _base_valid()
    # mark a free cluster as bad, then reference it from a file chain
    head = b.root_listing[0]["head"]
    chain = _chain_of(b.fat, head, b.max_cluster)
    target = chain[0]
    b.set_fat(target, FAT_BAD)
    return b.build()


def sample_fat12_sized() -> bytes:
    # A volume whose geometry yields fewer than 4085 data clusters is FAT12,
    # not FAT16, even though its type label claims FAT16.
    b = ImageBuilder(total_sectors=2048, bytes_per_sector=512,
                     sectors_per_cluster=1)
    b.add_file(b"SMALL   TXT", _payload("small", 200))
    return b.build()


# ---------------------------------------------------------------------------
# VFAT long-name samples
# ---------------------------------------------------------------------------
def _sf(alias: str) -> bytes:
    """Encode an 8.3 alias to the exact 11-byte directory name field."""
    return G.encode_name(alias)


def build_vfat_valid() -> bytes:
    """A legal FAT16/VFAT disk exercising every long-name shape.

    Mixed case preserved in LFN chains, spaces, multiple dots, Unicode, a
    255-code-unit maximum name, case-only 8.3 variation and an LFN directory.
    """
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC, volume_label="VFATDISK")
    # pure upper-case 8.3 -> single short slot only
    b.add_file(_sf("README.TXT"), b"VFAT sample readme\n" * 20)
    # classic long names with generated tilde aliases
    b.add_file(_sf("WELCOM~1.TXT"), _payload("vfat-welcome", 3000),
               long_name="Welcome To VFAT.txt")
    b.add_file(_sf("QUARTE~1.CSV"), _payload("vfat-report", 4096),
               long_name="quarterly.report.2026.csv")
    b.add_file(_sf("UNICOD~1.TXT"), "unicode 文档内容\n".encode("utf-8") * 8,
               long_name="文档资料.txt")
    # mixed-case name that still folds to a legal 8.3 field: the short
    # entry is NOT a tilde alias, the LFN only preserves the original case.
    b.add_file(_sf("NOTES.TXT"), _payload("vfat-notes", 1200),
               long_name="Notes.TXT")
    # maximum legal length: 255 UTF-16 code units -> 20 LFN slots + short
    max_name = "A" * 251 + ".TXT"
    assert len(max_name.encode("utf-16-le")) // 2 == 255
    b.add_file(_sf("AAAAAA~1.TXT"), _payload("vfat-maxname", 500),
               long_name=max_name)
    # an LFN-backed subdirectory containing both long and plain entries
    sub = b.add_directory(_sf("LONGDI~1"), long_name="Long Dir Name")
    b.add_file(_sf("INSIDE~1.DAT"), _payload("vfat-inside", b.bpc * 2 + 77),
               parent_head=sub, long_name="Inside Long File.dat")
    b.add_file(_sf("PLAIN.TXT"), b"plain inside long dir\n" * 10,
               parent_head=sub)
    image = b.build()
    from io import BytesIO
    parsed = parse_image(BytesIO(image), len(image))
    tree = parsed.tree()
    root_names = [c["name"] for c in tree["children"]]
    assert "Welcome To VFAT.txt" in root_names
    assert "文档资料.txt" in root_names
    assert "Notes.TXT" in root_names
    assert any(c["name"] == "Long Dir Name" for c in tree["children"])
    return image


def _short_slot(b: ImageBuilder, name11: bytes, attr: int, head: int,
                size: int) -> bytes:
    item = {"name": name11, "attr": attr, "head": head, "size": size}
    return b._entry_bytes(item)


def build_vfat_scattered() -> bytes:
    """Valid single-cluster subdirectory with scattered deleted slots.

    The ``CHURN`` directory fills its 32 slots (1 KiB cluster) with dot/dotdot,
    six live plain files, four LFN groups and isolated 0xE5 holes (including
    an adjacent pair at the tail). A long-name write into this directory must
    tighten the slots (and/or extend the chain) rather than fail with a
    contiguous-slot allocation error.
    """
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC, volume_label="CHURNDISK")
    churn = b.add_directory(b"CHURN      ")  # allocates one 1 KiB cluster
    # allocate one cluster per live plain file and give them payloads
    keeps: list[int] = []
    for i in range(6):
        head = b.allocate_contiguous(1)[0]
        keeps.append(head)
        b._write_chain_data([head], _payload(f"churn-keep{i}", 100 + i * 17))
    # allocate clusters for the four LFN-backed files
    lfn_files = [
        ("Scattered Long Name One.txt", _sf("SCATTE~1.TXT"), 300),
        ("Long.txt", _sf("LONG.TXT"), 200),
        ("Another Very Long File Name.dat", _sf("ANOTHE~1.DAT"), 400),
        ("MixCaseName.TXT", _sf("MIXCAS~1.TXT"), 250),
    ]
    lfn_heads: list[int] = []
    for _name, _field, size in lfn_files:
        head = b.allocate_contiguous(1)[0]
        lfn_heads.append(head)
        b._write_chain_data([head], _payload(f"churn-lfn-{len(lfn_heads)}", size))

    image = bytearray(b.build())
    cluster_off = b.cluster_offset(churn)
    cluster = bytearray(b.bpc)
    spc_slots = b.bpc // DIR_ENTRY_SIZE  # 32

    def put(slot: int, data: bytes) -> None:
        assert len(data) == DIR_ENTRY_SIZE
        cluster[slot * DIR_ENTRY_SIZE:(slot + 1) * DIR_ENTRY_SIZE] = data

    def deleted(slot: int) -> None:
        put(slot, bytes([0xE5]) + b"\x00" * (DIR_ENTRY_SIZE - 1))

    # slot 0/1: "." / ".."
    put(0, _short_slot(b, b".          ", DIR_ATTR | 0x10, churn, 0))
    put(1, _short_slot(b, b"..         ", DIR_ATTR | 0x10, 0, 0))
    # slot 2: KEEP0
    put(2, _short_slot(b, _sf("KEEP00.TXT"), 0x20, keeps[0], 100))
    deleted(3)
    # slots 4..7: LFN group A (3 LFN + short)
    a_slots = LFN.encode_lfn_chain(lfn_files[0][0], lfn_files[0][1])
    for k, s in enumerate(a_slots):
        put(4 + k, s)
    put(4 + len(a_slots), _short_slot(
        b, lfn_files[0][1], 0x20, lfn_heads[0], lfn_files[0][2]))
    deleted(8)
    put(9, _short_slot(b, _sf("KEEP01.TXT"), 0x20, keeps[1], 117))
    deleted(10)
    # slots 11..12: case-only LFN B ("Long.txt" -> short LONG.TXT)
    b_slots = LFN.encode_lfn_chain(lfn_files[1][0], lfn_files[1][1])
    put(11, b_slots[0])
    put(12, _short_slot(b, lfn_files[1][1], 0x20, lfn_heads[1], 200))
    deleted(13)
    put(14, _short_slot(b, _sf("KEEP02.TXT"), 0x20, keeps[2], 134))
    deleted(15)
    # slots 16..19: LFN group C
    c_slots = LFN.encode_lfn_chain(lfn_files[2][0], lfn_files[2][1])
    for k, s in enumerate(c_slots):
        put(16 + k, s)
    put(16 + len(c_slots), _short_slot(
        b, lfn_files[2][1], 0x20, lfn_heads[2], lfn_files[2][2]))
    deleted(20)
    put(21, _short_slot(b, _sf("KEEP03.TXT"), 0x20, keeps[3], 151))
    deleted(22)
    # slots 23..25: LFN group D (2 LFN + short)
    d_slots = LFN.encode_lfn_chain(lfn_files[3][0], lfn_files[3][1])
    for k, s in enumerate(d_slots):
        put(23 + k, s)
    put(23 + len(d_slots), _short_slot(
        b, lfn_files[3][1], 0x20, lfn_heads[3], lfn_files[3][2]))
    deleted(26)
    put(27, _short_slot(b, _sf("KEEP04.TXT"), 0x20, keeps[4], 168))
    deleted(28)
    put(29, _short_slot(b, _sf("KEEP05.TXT"), 0x20, keeps[5], 185))
    deleted(30)
    deleted(31)
    assert spc_slots == 32
    image[cluster_off:cluster_off + b.bpc] = bytes(cluster)

    from io import BytesIO
    parsed = parse_image(BytesIO(bytes(image)), len(image))
    churn_entry = parsed.resolve(["CHURN"])
    names = [c.display_name for c in churn_entry.children]
    assert "Scattered Long Name One.txt" in names
    assert "Long.txt" in names
    assert "Another Very Long File Name.dat" in names
    assert "MixCaseName.TXT" in names
    holes = sum(
        1 for i in range(32)
        if image[cluster_off + i * DIR_ENTRY_SIZE] == 0xE5
    )
    assert holes == 11, holes
    return bytes(image)


def _vfat_base_parsed() -> tuple[bytearray, object]:
    image = bytearray(build_vfat_valid())
    from io import BytesIO
    parsed = parse_image(BytesIO(bytes(image)), len(image))
    return image, parsed


def _find_lfn_entry(parsed, long_name: str):
    for e in parsed.all_entries:
        if e.long_name == long_name:
            return e
    raise KeyError(long_name)


def sample_bad_lfn_orphan() -> bytes:
    # A live 0x0F chain whose companion short slot is deleted (0xE5): the
    # run is orphaned and the validator must reject it with an offset.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    image[entry.entry_offset] = 0xE5
    return bytes(image)


def sample_bad_lfn_order() -> bytes:
    # Corrupt the leader sequence byte of a two-slot chain (0x42 -> 0x41).
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    off = entry.lfn_offsets[0]
    assert image[off] == 0x42
    image[off] = 0x41
    return bytes(image)


def sample_bad_lfn_checksum() -> bytes:
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    off = entry.lfn_offsets[0] + 13
    image[off] ^= 0xFF
    return bytes(image)


def sample_bad_lfn_type() -> bytes:
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    off = entry.lfn_offsets[0] + 12
    image[off] = 0x01
    return bytes(image)


def sample_bad_lfn_bad_utf16() -> bytes:
    # Turn the first name unit of the leader slot into a lone high surrogate.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    off = entry.lfn_offsets[0] + 1
    image[off] = 0x00
    image[off + 1] = 0xD8
    return bytes(image)


def sample_bad_lfn_padding() -> bytes:
    # In the one-slot "Notes.TXT" chain, overwrite a 0xFFFF padding unit with
    # an ordinary character after the NUL terminator.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Notes.TXT")
    off = entry.lfn_offsets[0] + 28  # first unit of LFN_NAME3 (padding idx 10)
    assert struct.unpack_from("<H", image, off)[0] == 0xFFFF
    struct.pack_into("<H", image, off, 0x0041)
    return bytes(image)


def sample_bad_lfn_illegal_char() -> bytes:
    # Replace the first long-name character 'W' with a forbidden '"'.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    off = entry.lfn_offsets[0] + 1
    image[off] = ord('"')
    image[off + 1] = 0x00
    return bytes(image)


def sample_bad_lfn_trailing_dot() -> bytes:
    # Change the final character of "Notes.TXT" to a dot -> trailing dot name.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Notes.TXT")
    # last name unit (index 8) lives in Name2 region: offset +16 + (8-5)*2 = +22
    off = entry.lfn_offsets[0] + 22
    assert struct.unpack_from("<H", image, off)[0] == ord('T')
    struct.pack_into("<H", image, off, ord('.'))
    return bytes(image)


def sample_bad_lfn_trailing_space() -> bytes:
    # Same chain, but the final character becomes a space -> trailing space.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Notes.TXT")
    off = entry.lfn_offsets[0] + 22
    assert struct.unpack_from("<H", image, off)[0] == ord('T')
    struct.pack_into("<H", image, off, ord(' '))
    return bytes(image)


def sample_bad_lfn_duplicate() -> bytes:
    # Root already contains plain 8.3 DUPNAME.TXT; add an LFN entry whose
    # long name folds to the same namespace key (the LFN checksum is computed
    # against its own distinct short alias, so only the namespace collision
    # is wrong).
    b = ImageBuilder(TOTAL_SECTORS, BPS, SPC)
    b.add_file(_sf("DUPNAME.TXT"), _payload("dup-plain", 200))
    b.add_file(_sf("OTHER.TXT"), _payload("dup-lfn", 200),
               long_name="DUPNAME.TXT")
    return b.build()


def sample_bad_lfn_firstcluster() -> bytes:
    # Point an LFN-backed file's short entry at a cluster beyond the data
    # region -> bad_cluster_reference carrying the cluster number.
    image, parsed = _vfat_base_parsed()
    entry = _find_lfn_entry(parsed, "Welcome To VFAT.txt")
    bad_cluster = parsed.geo.max_cluster + 50
    struct.pack_into("<H", image, entry.entry_offset + DIR_FST_CLUS_LO,
                      bad_cluster)
    return bytes(image)


SAMPLES = {
    "valid-fragmented.img": build_fragmented_valid,
    "valid-small.img": build_small_valid,
    "valid-vfat.img": build_vfat_valid,
    "valid-vfat-scattered.img": build_vfat_scattered,
    "bad-01-signature.img": sample_bad_signature,
    "bad-02-bpb.img": sample_bad_bpb,
    "bad-03-truncated.img": sample_truncated,
    "bad-04-fat-mismatch.img": sample_fat_mismatch,
    "bad-05-chain-loop.img": sample_chain_loop,
    "bad-06-directory-cycle.img": sample_directory_cycle,
    "bad-07-bad-cluster.img": sample_bad_cluster_ref,
    "bad-08-cross-linked.img": sample_cross_linked,
    "bad-09-orphan.img": sample_orphan,
    "bad-10-dotdot-wrong.img": sample_dotdot_wrong,
    "bad-11-length-mismatch.img": sample_length_mismatch,
    "bad-12-bad-marker-referenced.img": sample_bad_marker,
    "bad-13-fat12-sized.img": sample_fat12_sized,
    "bad-14-lfn-orphan.img": sample_bad_lfn_orphan,
    "bad-15-lfn-order.img": sample_bad_lfn_order,
    "bad-16-lfn-checksum.img": sample_bad_lfn_checksum,
    "bad-17-lfn-type.img": sample_bad_lfn_type,
    "bad-18-lfn-bad-utf16.img": sample_bad_lfn_bad_utf16,
    "bad-19-lfn-padding.img": sample_bad_lfn_padding,
    "bad-20-lfn-illegal-char.img": sample_bad_lfn_illegal_char,
    "bad-21-lfn-trailing-dot.img": sample_bad_lfn_trailing_dot,
    "bad-22-lfn-duplicate.img": sample_bad_lfn_duplicate,
    "bad-23-lfn-firstcluster.img": sample_bad_lfn_firstcluster,
    "bad-24-lfn-trailing-space.img": sample_bad_lfn_trailing_space,
}

# Every bad sample must fail validation with this expected error code.
EXPECTED_BAD_CODES = {
    "bad-01-signature.img": "invalid_signature",
    "bad-02-bpb.img": "invalid_bpb",
    "bad-03-truncated.img": "truncated_image",
    "bad-04-fat-mismatch.img": "fat_mismatch",
    "bad-05-chain-loop.img": "bad_cluster_chain",
    "bad-06-directory-cycle.img": "directory_cycle",
    "bad-07-bad-cluster.img": "bad_cluster_reference",
    "bad-08-cross-linked.img": "cross_linked_cluster",
    "bad-09-orphan.img": "orphan_cluster",
    "bad-10-dotdot-wrong.img": "bad_directory_entry",
    "bad-11-length-mismatch.img": "length_cluster_mismatch",
    "bad-12-bad-marker-referenced.img": "bad_cluster_reference",
    "bad-13-fat12-sized.img": "bad_cluster_chain",
    "bad-14-lfn-orphan.img": "bad_directory_entry",
    "bad-15-lfn-order.img": "bad_directory_entry",
    "bad-16-lfn-checksum.img": "bad_directory_entry",
    "bad-17-lfn-type.img": "bad_directory_entry",
    "bad-18-lfn-bad-utf16.img": "bad_directory_entry",
    "bad-19-lfn-padding.img": "bad_directory_entry",
    "bad-20-lfn-illegal-char.img": "bad_directory_entry",
    "bad-21-lfn-trailing-dot.img": "bad_directory_entry",
    "bad-22-lfn-duplicate.img": "bad_directory_entry",
    "bad-23-lfn-firstcluster.img": "bad_cluster_reference",
    "bad-24-lfn-trailing-space.img": "bad_directory_entry",
}


def generate(out_dir: str) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    manifest = {}
    from io import BytesIO
    for name, factory in SAMPLES.items():
        data = factory()
        path = os.path.join(out_dir, name)
        with open(path, "wb") as f:
            f.write(data)
        info = {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "valid": not name.startswith("bad-"),
        }
        try:
            parsed = parse_image(BytesIO(data), len(data))
            info["validation"] = "accepted"
            info["stats"] = parsed.stats()
        except FatError as exc:
            info["validation"] = "rejected"
            info["error"] = exc.to_dict()
            if name in EXPECTED_BAD_CODES:
                assert exc.code == EXPECTED_BAD_CODES[name], (
                    name, exc.code, EXPECTED_BAD_CODES[name],
                )
        manifest[name] = info
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    return manifest


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else "samples"
    manifest = generate(out)
    for name, info in sorted(manifest.items()):
        print(f"{name:35s} {info['validation']:9s} "
              f"{info['size']:8d}  {info['sha256'][:16]}...")
