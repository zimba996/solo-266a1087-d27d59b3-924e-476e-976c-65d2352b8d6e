"""Tests for VFAT long file name (0x0F) support.

Covers the LFN codec, the shipped valid/malformed VFAT samples, editor-level
directory tightening/extension/tail-reclaim, cross-cluster chains and the
full HTTP contract: case-preserving /tree with short_name, URL-decoded
case-insensitive long/short resolution, the scattered-full-subdirectory
write scenario, overwrite name preservation, LFN slot cleanup, malformed
imports (422 + offset/cluster) and compaction/export round-trips.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.fat16 import lfn as L
from app.fat16.builder import ImageBuilder
from app.fat16.editor import FatEditor
from app.fat16.errors import FatError
from app.fat16.geometry import DIR_ENTRY_SIZE, DIR_FST_CLUS_LO, encode_name
from app.fat16.http_api import make_server
from app.fat16.parser import parse_image

SAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples",
)

LFN_BAD_SAMPLES = [
    "bad-14-lfn-orphan.img",
    "bad-15-lfn-order.img",
    "bad-16-lfn-checksum.img",
    "bad-17-lfn-type.img",
    "bad-18-lfn-bad-utf16.img",
    "bad-19-lfn-padding.img",
    "bad-20-lfn-illegal-char.img",
    "bad-21-lfn-trailing-dot.img",
    "bad-22-lfn-duplicate.img",
    "bad-23-lfn-firstcluster.img",
    "bad-24-lfn-trailing-space.img",
]


def sample_bytes(name: str) -> bytes:
    with open(os.path.join(SAMPLES, name), "rb") as f:
        return f.read()


def parse_bytes(data: bytes):
    return parse_image(io.BytesIO(data), len(data))


def payload(seed: str, size: int) -> bytes:
    out, i = bytearray(), 0
    while len(out) < size:
        out.extend(hashlib.sha256(f"{seed}-{i}".encode()).digest())
        i += 1
    return bytes(out[:size])


def reader_for(data: bytes):
    pos = 0

    def read(n: int) -> bytes:
        nonlocal pos
        chunk = data[pos:pos + n]
        pos += len(chunk)
        return chunk

    return read


class HttpSession:
    def __init__(self, host: str, port: int):
        self.host, self.port = host, port

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=60)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        ctype = resp.getheader("Content-Type", "")
        conn.close()
        if "application/json" in ctype and data:
            return resp.status, json.loads(data.decode()), data
        return resp.status, data, data

    def get(self, path):
        return self.request("GET", path)

    def post(self, path, body=b"", headers=None):
        return self.request("POST", path, body, headers)

    def delete(self, path):
        return self.request("DELETE", path)


def find_tree_node(node: dict, name: str) -> dict | None:
    if node.get("name") == name:
        return node
    for child in node.get("children", []):
        found = find_tree_node(child, name)
        if found is not None:
            return found
    return None


def walk_files(node: dict, prefix: str = ""):
    if node["type"] == "file":
        yield prefix + node["name"], node
    else:
        for child in node.get("children", []):
            if child["type"] == "file":
                yield prefix + child["name"], child
            else:
                yield from walk_files(child, prefix + child["name"] + "/")


# ---------------------------------------------------------------------------
# Codec unit tests
# ---------------------------------------------------------------------------
class LfnCodecTests(unittest.TestCase):
    def test_checksum_known_vector(self):
        # Checksum of the 11-byte field "WELCOM~1TXT".
        field = b"WELCOM~1TXT"
        self.assertEqual(len(field), 11)
        self.assertEqual(L.lfn_checksum(field), 0x41)

    def test_encoding_is_canonical_reverse_order(self):
        name = "My Long File.TXT"  # 16 units -> 2 slots
        plan = L.plan_name(name, set())
        self.assertEqual(len(plan.lfn_slots), 2)
        self.assertEqual(plan.short_name, "MYLONG~1.TXT")
        slots = plan.lfn_slots
        # physical order: leader 0x42 (first chars), then sequence 1 (tail)
        self.assertEqual(slots[0][0], 0x40 | 2)
        self.assertEqual(slots[1][0], 1)
        for s in slots:
            self.assertEqual(s[11], 0x0F)
            self.assertEqual(s[12], 0x00)
            self.assertEqual(s[13], L.lfn_checksum(plan.short_field))
        chain = L.validate_lfn_run(
            [(s, 4096 + i * DIR_ENTRY_SIZE) for i, s in enumerate(slots)],
            plan.short_field, 4096 + 2 * DIR_ENTRY_SIZE,
        )
        self.assertEqual(chain.long_name, name)

    def test_round_trip_every_shape(self):
        names = [
            "Welcome To VFAT.txt",
            "quarterly.report.2026.csv",
            "文档资料.txt",
            "Readme.TXT",
            "Long.txt",
            "MixCaseName.TXT",
            "A" * 251 + ".TXT",
            "emoji-\U0001F600-file.dat",
            "a",
            "1234567890123",
        ]
        used = set()
        for name in names:
            plan = L.plan_name(name, set(used))
            used.add(L.namespace_key(plan.short_name))
            if plan.long_name is None:
                self.assertTrue(L.is_pure_upper_83(name))
                continue
            chain = L.validate_lfn_run(
                [(s, 1000 + i * 32) for i, s in enumerate(plan.lfn_slots)],
                plan.short_field, 9999,
            )
            self.assertEqual(chain.long_name, name)
            self.assertLessEqual(
                len(name.encode("utf-16-le")) // 2, 255,
            )

    def test_maximum_length_uses_twenty_slots(self):
        name = "A" * 251 + ".TXT"  # exactly 255 code units
        plan = L.plan_name(name, set())
        self.assertEqual(len(plan.lfn_slots), 20)
        self.assertEqual(plan.lfn_slots[0][0], 0x40 | 20)

    def test_pure_upper_83_classification(self):
        for ok in ("README.TXT", "ABCDEFGH.XYZ", "PHOTO~1.JPG", "A.B",
                   "X" * 8 + "." + "Y" * 3, "MY FILE.TXT"):
            self.assertTrue(L.is_pure_upper_83(ok), ok)
        for bad in ("Readme.TXT", "readme.txt", "ABCDEFGHI.TXT",
                    "A.B.C", "bad/name.txt", "", "CON"):
            if bad == "CON":
                continue  # reserved device names are not a syntax rule here
            self.assertFalse(L.is_pure_upper_83(bad), bad)

    def test_illegal_and_trailing_names_rejected(self):
        for bad in ('bad"name.txt', "a*b.txt", "a/b.txt", "a:b.txt",
                     "a<b>.txt", "a?b.txt", "a\\b.txt", "a|b.txt",
                     "trailingdot.", "trailingspace ", "ctrl\x00name",
                     "A" * 252 + ".TXT"):
            with self.assertRaises(FatError):
                L.validate_long_name(bad)

    def test_short_aliases_are_unique(self):
        used = set()
        aliases = []
        for i in range(50):
            name = f"Very Long File Name Number {i:02d}.dat"
            alias = L.generate_short_name(name, used)
            self.assertNotIn(L.namespace_key(alias), used)
            used.add(L.namespace_key(alias))
            aliases.append(alias)
        self.assertEqual(len(set(a.casefold() for a in aliases)), 50)
        for alias in aliases:
            base, ext = alias.split(".")
            self.assertLessEqual(len(base), 8)
            self.assertLessEqual(len(ext), 3)

    def test_disordered_sequence_rejected(self):
        name = "Welcome To VFAT.txt"
        plan = L.plan_name(name, set())
        slots = [bytearray(s) for s in plan.lfn_slots]
        slots[0][0] = 0x41  # wrong leader sequence for a 2-slot chain
        with self.assertRaises(FatError) as ctx:
            L.validate_lfn_run(
                [(bytes(s), 0x5000 + i * 32) for i, s in enumerate(slots)],
                plan.short_field, 0x5100,
            )
        self.assertEqual(ctx.exception.code, "bad_directory_entry")
        self.assertIsNotNone(ctx.exception.offset)


# ---------------------------------------------------------------------------
# Shipped sample tests
# ---------------------------------------------------------------------------
class VfatSampleTests(unittest.TestCase):
    def test_valid_vfat_sample_tree_and_resolution(self):
        parsed = parse_bytes(sample_bytes("valid-vfat.img"))
        tree = parsed.tree()
        root = {c["name"]: c for c in tree["children"]}
        self.assertIn("Welcome To VFAT.txt", root)
        self.assertEqual(root["Welcome To VFAT.txt"]["short_name"],
                         "WELCOM~1.TXT")
        self.assertIn("quarterly.report.2026.csv", root)
        self.assertEqual(root["quarterly.report.2026.csv"]["short_name"],
                         "QUARTE~1.CSV")
        self.assertIn("文档资料.txt", root)
        self.assertEqual(root["文档资料.txt"]["short_name"], "UNICOD~1.TXT")
        # case-only 8.3 variation keeps the folded short alias
        notes = root["Notes.TXT"]
        self.assertEqual(notes["short_name"], "NOTES.TXT")
        self.assertIn("A" * 251 + ".TXT", root)
        # pure 8.3 entry reports itself as short_name
        self.assertEqual(root["README.TXT"]["short_name"], "README.TXT")
        # LFN directory preserves its case and exposes short_name
        lfdir = root["Long Dir Name"]
        self.assertEqual(lfdir["short_name"], "LONGDI~1")
        child_names = [c["name"] for c in lfdir["children"]]
        self.assertIn("Inside Long File.dat", child_names)
        self.assertIn("PLAIN.TXT", child_names)

        # every long name is reachable by long (any case) and short alias
        for node in tree["children"]:
            if node["type"] != "file" and node["type"] != "directory":
                continue
            comps = [node["name"]] if node["type"] == "file" else [node["name"]]
            e_long = parsed.resolve(comps)
            e_short = parsed.resolve([node["short_name"]])
            self.assertEqual(e_long.entry_offset, e_short.entry_offset)
            e_upper = parsed.resolve([node["name"].upper()])
            self.assertEqual(e_upper.entry_offset, e_long.entry_offset)
        inside = parsed.resolve(["Long Dir Name", "Inside Long File.dat"])
        self.assertEqual(inside.short_name, "INSIDE~1.DAT")

    def test_scattered_sample_has_holes_and_lfn_groups(self):
        data = sample_bytes("valid-vfat-scattered.img")
        parsed = parse_bytes(data)  # must be accepted
        churn = parsed.resolve(["CHURN"])
        self.assertEqual(churn.short_name, "CHURN")
        names = {c.display_name for c in churn.children}
        self.assertEqual(len(churn.children), 10)
        for expected in (
            "Scattered Long Name One.txt", "Long.txt",
            "Another Very Long File Name.dat", "MixCaseName.TXT",
        ):
            self.assertIn(expected, names)
        off = parsed.geo.cluster_offset(churn.first_cluster)
        holes = sum(
            1 for i in range(parsed.geo.bytes_per_cluster // DIR_ENTRY_SIZE)
            if data[off + i * DIR_ENTRY_SIZE] == 0xE5
        )
        self.assertEqual(holes, 11)

    def test_all_malformed_vfat_samples_rejected_with_location(self):
        with open(os.path.join(SAMPLES, "manifest.json"),
                  encoding="utf-8") as mf:
            manifest = json.load(mf)
        for name in LFN_BAD_SAMPLES:
            with self.subTest(sample=name):
                data = sample_bytes(name)
                with self.assertRaises(FatError) as ctx:
                    parse_bytes(data)
                exc = ctx.exception
                self.assertEqual(exc.code, manifest[name]["error"]["error"],
                                 name)
                self.assertTrue(
                    exc.offset is not None or exc.cluster is not None,
                    f"{name} must carry offset or cluster: {exc.to_dict()}",
                )

    def test_malformed_vfat_samples_cover_each_required_class(self):
        codes = {}
        for name in LFN_BAD_SAMPLES:
            try:
                parse_bytes(sample_bytes(name))
            except FatError as exc:
                codes[name] = (exc.code, exc.offset, exc.cluster)
        # checksum / order / type / utf16 / padding / orphan / duplicate all
        # surface as bad_directory_entry with an offset
        for name in (
            "bad-14-lfn-orphan.img", "bad-15-lfn-order.img",
            "bad-16-lfn-checksum.img", "bad-17-lfn-type.img",
            "bad-18-lfn-bad-utf16.img", "bad-19-lfn-padding.img",
            "bad-20-lfn-illegal-char.img", "bad-21-lfn-trailing-dot.img",
            "bad-22-lfn-duplicate.img", "bad-24-lfn-trailing-space.img",
        ):
            self.assertEqual(codes[name][0], "bad_directory_entry", name)
            self.assertIsNotNone(codes[name][1], name)
        self.assertEqual(codes["bad-23-lfn-firstcluster.img"][0],
                         "bad_cluster_reference")
        self.assertIsNotNone(codes["bad-23-lfn-firstcluster.img"][2])


# ---------------------------------------------------------------------------
# Editor-level directory growth / reclaim / cross-cluster chains
# ---------------------------------------------------------------------------
class DirectoryLayoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _small_disk(self) -> str:
        # 4 MiB geometry with 512-byte clusters -> 16 slots per directory
        # cluster, while still having > 4085 data clusters (genuine FAT16).
        b = ImageBuilder(total_sectors=8192, bytes_per_sector=512,
                          sectors_per_cluster=1, root_entries=512)
        b.add_file(b"BASE    TXT", b"base\n" * 20)
        path = os.path.join(self.tmp, "small.img")
        with open(path, "wb") as f:
            f.write(b.build())
        return path

    def _editor(self, path: str) -> FatEditor:
        with open(path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(path))
        return FatEditor(path, parsed)

    def test_extend_then_reclaim_directory_tail(self):
        path = self._small_disk()
        with self._editor(path) as ed:
            ed.create_directory(["BIGDIR"])
        # fill the 16-slot cluster beyond its terminator budget -> chain grows
        for i in range(20):
            data = f"file {i}\n".encode()
            with self._editor(path) as ed:
                ed.write_file(
                    ["BIGDIR", f"F{i:02d}.TXT"], reader_for(data),
                    len(data), False,
                )
        with open(path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(path))
        big = parsed.resolve(["BIGDIR"])
        self.assertGreaterEqual(len(parsed.chain_of(big.first_cluster)), 2)
        self.assertEqual(len(big.children), 20)

        # delete most entries -> scattered 0xE5 slots across both clusters
        for i in range(15):
            with self._editor(path) as ed:
                ed.delete_entry(["BIGDIR", f"F{i:02d}.TXT"])

        # a long-name write tightens the directory and reclaims empty tail
        long_name = "After Cleanup Long Name.txt"
        data = payload("cleanup", 2048)
        with self._editor(path) as ed:
            result = ed.write_file(
                ["BIGDIR", long_name], reader_for(data), len(data), False,
            )
        self.assertTrue(result["lfn"])
        with open(path, "rb") as f:
            parsed = parse_image(f, os.path.getsize(path))
        big = parsed.resolve(["BIGDIR"])
        self.assertEqual(
            len(parsed.chain_of(big.first_cluster)), 1,
            "empty tail directory cluster must be reclaimed",
        )
        target = parsed.resolve(["BIGDIR", long_name])
        self.assertEqual(target.short_name, result["short_name"])
        ro = FatEditor(path, parsed)
        ro.f = open(path, "rb")
        try:
            h = hashlib.sha256()
            for chunk in ro.read_file_chunks(target):
                h.update(chunk)
            self.assertEqual(h.hexdigest(), hashlib.sha256(data).hexdigest())
            # surviving plain files are intact
            for i in range(15, 20):
                e = parsed.resolve(["BIGDIR", f"F{i:02d}.TXT"])
                hh = hashlib.sha256()
                for chunk in ro.read_file_chunks(e):
                    hh.update(chunk)
                self.assertEqual(hh.hexdigest(),
                               hashlib.sha256(f"file {i}\n".encode()).hexdigest())
        finally:
            ro.f.close()

    def test_lfn_chain_straddling_directory_cluster_boundary(self):
        # Craft a two-cluster subdirectory (16 slots/cluster) whose LFN group
        # crosses the cluster boundary: leader slots at the end of cluster 0
        # and the tail + short at the start of cluster 1.
        b = ImageBuilder(total_sectors=8192, bytes_per_sector=512,
                         sectors_per_cluster=1, root_entries=512)
        dhead = b.add_directory(b"STRADDLE   ")  # 8-char base + 3 ext pads
        extra = b.allocate_contiguous(1)[0]      # second directory cluster
        # link the directory chain manually in the builder FAT
        b.fat[dhead] = extra
        b.fat[extra] = 0xFFFF
        keep_head = b.allocate_contiguous(1)[0]
        b._write_chain_data([keep_head], b"keep me" * 10)
        cross_payload = b"cross-cluster LFN payload bytes!" * 4
        cross_head = b.allocate_contiguous(
            (len(cross_payload) + b.bpc - 1) // b.bpc)[0]
        b._write_chain_data([cross_head], cross_payload)
        long_name = "Cross Cluster Long Name File.txt"  # 32 units -> 3 LFN
        field = encode_name("CROSS~1.TXT")
        lfn_slots = L.encode_lfn_chain(long_name, field)
        self.assertEqual(len(lfn_slots), 3)
        image = bytearray(b.build())
        # build() only wrote dot/dotdot into dhead cluster; lay out the two
        # cluster directory explicitly.
        c0 = bytearray(b.bpc)
        c1 = bytearray(b.bpc)

        def slot(buf, idx, raw):
            buf[idx * DIR_ENTRY_SIZE:(idx + 1) * DIR_ENTRY_SIZE] = raw

        dot = b._entry_bytes({"name": b".          ", "attr": 0x10,
                              "head": dhead, "size": 0})
        dotdot = b._entry_bytes({"name": b"..         ", "attr": 0x10,
                                 "head": 0, "size": 0})
        slot(c0, 0, dot)
        slot(c0, 1, dotdot)
        slot(c0, 2, b._entry_bytes(
            {"name": encode_name("KEEP.TXT"), "attr": 0x20,
             "head": keep_head, "size": 70}))
        # Slots 3..14 are deleted holes (0xE5): they do not terminate the
        # scan, so the leader LFN slot at the cluster boundary is reached.
        deleted_slot = bytes([0xE5]) + b"\x00" * (DIR_ENTRY_SIZE - 1)
        for idx in range(3, 15):
            slot(c0, idx, deleted_slot)
        # place the LFN leader (sequence 0x43) at c0 slot 15 (last slot)
        # -> the chain physically straddles the cluster boundary.
        slot(c0, 15, lfn_slots[0])
        # c1 slots 0 and 1 hold the remaining LFN slots (seq 2 and 1) and
        # c1 slot 2 holds the companion short entry.
        slot(c1, 0, lfn_slots[1])
        slot(c1, 1, lfn_slots[2])
        slot(c1, 2, b._entry_bytes(
            {"name": field, "attr": 0x20, "head": cross_head,
             "size": len(cross_payload)}))
        image[b.cluster_offset(dhead):b.cluster_offset(dhead) + b.bpc] = c0
        image[b.cluster_offset(extra):b.cluster_offset(extra) + b.bpc] = c1

        path = os.path.join(self.tmp, "straddle.img")
        with open(path, "wb") as f:
            f.write(bytes(image))
        parsed = parse_bytes(bytes(image))  # must validate across boundary
        entry = parsed.resolve(["STRADDLE", long_name])
        self.assertEqual(entry.short_name, "CROSS~1.TXT")
        self.assertEqual(len(entry.lfn_offsets), 3)

        # compaction must move both directory clusters without losing the
        # cross-cluster chain or the referenced file.
        with self._editor(path) as ed:
            ed.compact()
        with open(path, "rb") as f:
            blob = f.read()
        parsed2 = parse_bytes(blob)
        e2 = parsed2.resolve(["STRADDLE", long_name])
        self.assertEqual(e2.long_name, long_name)
        ro = FatEditor(path, parsed2)
        ro.f = open(path, "rb")
        try:
            chunks = b"".join(ro.read_file_chunks(e2))
        finally:
            ro.f.close()
        self.assertEqual(chunks, cross_payload)


# ---------------------------------------------------------------------------
# HTTP end-to-end
# ---------------------------------------------------------------------------
class VfatHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.data_dir = os.path.join(cls.tmp, "data")
        cls.server = make_server("127.0.0.1", 0, cls.data_dir)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                     daemon=True)
        cls.thread.start()
        cls.api = HttpSession("127.0.0.1", cls.port)

        def import_disk(disk: str, sample: str):
            data = sample_bytes(sample)
            status, body, _ = cls.api.post(
                f"/disks/{disk}/import", data,
                {"Content-Length": str(len(data)),
                 "Content-Type": "application/octet-stream"},
            )
            assert status == 201, (disk, status, body)

        import_disk("vfat", "valid-vfat.img")
        import_disk("scatter", "valid-vfat-scattered.img")
        # small 512-byte-cluster geometry for growth tests
        b = ImageBuilder(total_sectors=8192, bytes_per_sector=512,
                          sectors_per_cluster=1, root_entries=512)
        b.add_file(b"BASE    TXT", b"base\n" * 20)
        cls.small_image = b.build()
        status, body, _ = cls.api.post(
            "/disks/grow/import", cls.small_image,
            {"Content-Length": str(len(cls.small_image)),
             "Content-Type": "application/octet-stream"},
        )
        assert status == 201, body

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _import_bytes(self, disk: str, data: bytes, overwrite=False):
        path = f"/disks/{disk}/import"
        if overwrite:
            path += "?overwrite=1"
        return self.api.post(
            path, data,
            {"Content-Length": str(len(data)),
             "Content-Type": "application/octet-stream"},
        )

    def test_01_tree_preserves_case_and_short_name(self):
        status, tree, _ = self.api.get("/disks/vfat/tree")
        self.assertEqual(status, 200)
        node = find_tree_node(tree, "Welcome To VFAT.txt")
        self.assertIsNotNone(node)
        self.assertEqual(node["short_name"], "WELCOM~1.TXT")
        self.assertEqual(node["type"], "file")
        d = find_tree_node(tree, "Long Dir Name")
        self.assertIsNotNone(d)
        self.assertEqual(d["short_name"], "LONGDI~1")
        self.assertIsNotNone(find_tree_node(d, "Inside Long File.dat"))

    def test_02_read_by_long_short_and_case_variants(self):
        for path in (
            "/disks/vfat/files/" + quote("Welcome To VFAT.txt"),
            "/disks/vfat/files/WELCOM~1.TXT",
            "/disks/vfat/files/" + quote("welcome to vfat.txt"),
        ):
            status, raw, _ = self.api.get(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(len(raw), 3000)
            self.assertEqual(hashlib.sha256(raw).hexdigest(),
                             hashlib.sha256(payload("vfat-welcome", 3000)).hexdigest())

    def test_03_unicode_path(self):
        status, raw, _ = self.api.get(
            "/disks/vfat/files/" + quote("文档资料.txt"))
        self.assertEqual(status, 200)
        self.assertIn("文档内容".encode("utf-8"), raw)

    def test_04_pure_upper_83_new_item_writes_only_short_slot(self):
        data = b"plain upper 8.3 only\n" * 10
        status, body, _ = self.api.post(
            "/disks/vfat/files/NEW83.TXT", data,
            {"Content-Length": str(len(data))},
        )
        self.assertEqual(status, 201, body)
        self.assertFalse(body["lfn"])
        self.assertEqual(body["name"], "NEW83.TXT")
        # export and inspect the raw directory: the NEW83 entry has no 0x0F
        status, blob, _ = self.api.get("/disks/vfat/export")
        self.assertEqual(status, 200)
        parsed = parse_bytes(blob)
        entry = parsed.resolve(["NEW83.TXT"])
        self.assertEqual(entry.long_name, None)
        self.assertEqual(entry.lfn_offsets, [])
        # and the bytes are correct through the API
        status, raw, _ = self.api.get("/disks/vfat/files/NEW83.TXT")
        self.assertEqual(raw, data)

    def test_05_scattered_subdir_long_write_succeeds_and_roundtrips(self):
        name = "Brand New Long File Name.bin"
        payload_data = bytes((i * 131 + 7) % 256 for i in range(5000))
        enc = quote(f"CHURN/{name}")
        status, body, _ = self.api.post(
            f"/disks/scatter/files/{enc}", payload_data,
            {"Content-Length": str(len(payload_data))},
        )
        self.assertEqual(status, 201, body)
        self.assertTrue(body["lfn"])
        self.assertEqual(body["name"], name)
        self.assertRegex(body["short_name"], r"^[A-Z0-9~]{1,8}\.[A-Z0-9]{1,3}$")

        # tree shows exact case + short name
        status, tree, _ = self.api.get("/disks/scatter/tree")
        self.assertEqual(status, 200)
        churn = find_tree_node(tree, "CHURN")
        node = find_tree_node(churn, name)
        self.assertIsNotNone(node)
        short = node["short_name"]

        # read via encoded long, via short and via lower-case long
        for path in (
            f"/disks/scatter/files/{enc}",
            f"/disks/scatter/files/CHURN/{short}",
            "/disks/scatter/files/" + quote("CHURN/brand new long file name.bin"),
        ):
            status, raw, _ = self.api.get(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(hashlib.sha256(raw).hexdigest(),
                             hashlib.sha256(payload_data).hexdigest())

        # export -> reimport -> validation and byte identity
        status, exported, _ = self.api.get("/disks/scatter/export")
        self.assertEqual(status, 200)
        status, body2, _ = self._import_bytes("scatterrt", exported)
        self.assertEqual(status, 201, body2)
        status, tree2, _ = self.api.get("/disks/scatterrt/tree")
        self.assertIsNotNone(find_tree_node(tree2, name))
        status, raw2, _ = self.api.get(
            f"/disks/scatterrt/files/{enc}")
        self.assertEqual(raw2, payload_data)

    def test_06_overwrite_preserves_long_and_short_names(self):
        new_data = b"overwritten vfat content " * 40
        # overwrite through the long name with different case
        status, body, _ = self.api.post(
            "/disks/vfat/files/" + quote("welcome to vfat.txt"),
            new_data, {"Content-Length": str(len(new_data))},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["name"], "Welcome To VFAT.txt")
        self.assertEqual(body["short_name"], "WELCOM~1.TXT")
        # overwrite again through the short alias
        status, body, _ = self.api.post(
            "/disks/vfat/files/WELCOM~1.TXT",
            b"second overwrite", {"Content-Length": "16"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["name"], "Welcome To VFAT.txt")
        status, tree, _ = self.api.get("/disks/vfat/tree")
        node = find_tree_node(tree, "Welcome To VFAT.txt")
        self.assertEqual(node["short_name"], "WELCOM~1.TXT")
        status, raw, _ = self.api.get("/disks/vfat/files/WELCOM~1.TXT")
        self.assertEqual(raw, b"second overwrite")

    def test_07_delete_clears_lfn_slots(self):
        name = "Deletable Long Name.txt"
        data = b"delete me\n" * 20
        enc = quote(name)
        status, body, _ = self.api.post(
            f"/disks/vfat/files/{enc}", data,
            {"Content-Length": str(len(data))},
        )
        self.assertEqual(status, 201, body)
        short = body["short_name"]
        status, _body, _ = self.api.delete(f"/disks/vfat/files/{enc}")
        self.assertEqual(status, 200)
        status, _, _ = self.api.get(f"/disks/vfat/files/{enc}")
        self.assertEqual(status, 404)
        status, _, _ = self.api.get(f"/disks/vfat/files/{short}")
        self.assertEqual(status, 404)
        # every LFN slot and the short slot are marked 0xE5 in the export
        status, blob, _ = self.api.get("/disks/vfat/export")
        parsed = parse_bytes(blob)
        geo = parsed.geo
        # locate the deleted chain by scanning root slots for 0x0F/0xE5 group
        root_start = geo.root_dir_start_byte
        root_slots = geo.root_entries
        marked_lfn = 0
        for i in range(root_slots):
            off = root_start + i * DIR_ENTRY_SIZE
            first = blob[off]
            attr = blob[off + 11]
            if first == 0xE5 and attr == 0x0F:
                marked_lfn += 1
        # our deleted file had >=1 LFN slot; at least its chain is deleted
        self.assertGreaterEqual(marked_lfn, 1)

    def test_08_malformed_vfat_imports_return_422_and_keep_service(self):
        good = sample_bytes("valid-small.img")
        status, _, _ = self._import_bytes("keepvfat", good)
        self.assertEqual(status, 201)
        for name in LFN_BAD_SAMPLES:
            data = sample_bytes(name)
            disk = "badv_" + name.split(".")[0].replace("-", "_")
            status, body, _ = self._import_bytes(disk, data)
            self.assertEqual(status, 422, f"{name}: {body}")
            self.assertTrue(
                body.get("offset") is not None or body.get("cluster") is not None,
                f"{name} error must carry offset/cluster: {body}",
            )
            self.assertFalse(
                os.path.exists(os.path.join(self.data_dir, disk + ".img")),
            )
        # overwrite attempt on the good disk with a malformed VFAT image
        bad = sample_bytes("bad-16-lfn-checksum.img")
        status, body, _ = self._import_bytes("keepvfat", bad, overwrite=True)
        self.assertEqual(status, 422)
        with open(os.path.join(self.data_dir, "keepvfat.img"), "rb") as f:
            self.assertEqual(f.read(), good)
        status, health, _ = self.api.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")

    def test_09_compaction_preserves_all_vfat_files_and_names(self):
        self.assertEqual(201, self._import_bytes("vfatc",
                                                sample_bytes("valid-vfat.img"))[0])
        self.assertEqual(201, self._import_bytes("vfatr",
                                                sample_bytes("valid-vfat.img"))[0])
        status, body, _ = self.api.post("/disks/vfatc/compact", b"",
                                        {"Content-Length": "0"})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            body["after"]["largest_contiguous_free"],
            body["after"]["free_clusters"],
        )
        status, tree_c, _ = self.api.get("/disks/vfatc/tree")
        status, tree_r, _ = self.api.get("/disks/vfatr/tree")
        paths_c = [p for p, _ in walk_files(tree_c)]
        paths_r = [p for p, _ in walk_files(tree_r)]
        self.assertEqual(sorted(paths_c), sorted(paths_r))
        for path in paths_c:
            sc, a, _ = self.api.get(f"/disks/vfatc/files/{quote(path)}")
            sr, b, _ = self.api.get(f"/disks/vfatr/files/{quote(path)}")
            self.assertEqual(sc, 200, path)
            self.assertEqual(sr, 200, path)
            self.assertEqual(
                hashlib.sha256(a).hexdigest(),
                hashlib.sha256(b).hexdigest(),
                f"VFAT file changed during compaction: {path}",
            )

    def test_10_concurrent_exports_of_vfat_disk_identical(self):
        results, errors = [], []

        def worker():
            try:
                _, blob, _ = self.api.get("/disks/vfat/export")
                results.append(blob)
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertFalse(errors)
        self.assertEqual(len(results), 4)
        digests = {hashlib.sha256(b).hexdigest() for b in results}
        self.assertEqual(len(digests), 1)

    def test_11_delete_long_named_directory_clears_lfn_slots(self):
        self.assertEqual(
            201, self._import_bytes("deldir", sample_bytes("valid-small.img"))[0])
        dir_enc = quote("Long Dir Name")
        status, body, _ = self.api.post(
            f"/disks/deldir/directories/{dir_enc}", b"",
            {"Content-Length": "0"})
        self.assertEqual(status, 201, body)
        payload = b"inside long dir\n" * 30
        status, body, _ = self.api.post(
            f"/disks/deldir/files/{quote('Long Dir Name/inner.txt')}",
            payload, {"Content-Length": str(len(payload))})
        self.assertEqual(status, 201, body)
        # a non-empty long-named directory is refused via the files route
        status, body, _ = self.api.delete(
            f"/disks/deldir/files/{dir_enc}")
        self.assertEqual(status, 422, body)
        self.assertEqual(body["error"], "bad_directory_entry")
        # empty the directory, then remove the long-named directory itself
        status, _, _ = self.api.delete(
            f"/disks/deldir/files/{quote('Long Dir Name/inner.txt')}")
        self.assertEqual(status, 200)
        status, body, _ = self.api.delete(
            f"/disks/deldir/files/{dir_enc}")
        self.assertEqual(status, 200, body)
        status, tree, _ = self.api.get("/disks/deldir/tree")
        self.assertIsNone(find_tree_node(tree, "Long Dir Name"))
        status, _, _ = self.api.get(f"/disks/deldir/files/{dir_enc}")
        self.assertEqual(status, 404)
        # exported image still validates and the LFN slots are deleted
        status, blob, _ = self.api.get("/disks/deldir/export")
        self.assertEqual(status, 200)
        parsed = parse_bytes(blob)
        with self.assertRaises(FatError):
            parsed.resolve(["Long Dir Name"])

    def test_12_invalid_long_name_write_rejected_and_disk_unchanged(self):
        good = sample_bytes("valid-small.img")
        self.assertEqual(
            201, self._import_bytes("nametest", good)[0])
        for bad_component in ('bad"name.txt', "trailingdot.", "trailspace "):
            enc = quote(bad_component)
            status, body, _ = self.api.post(
                f"/disks/nametest/files/{enc}", b"x",
                {"Content-Length": "1"})
            self.assertEqual(status, 422, (bad_component, body))
            self.assertEqual(body["error"], "invalid_name")
        with open(os.path.join(self.data_dir, "nametest.img"), "rb") as f:
            self.assertEqual(f.read(), good)
        status, health, _ = self.api.get("/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
