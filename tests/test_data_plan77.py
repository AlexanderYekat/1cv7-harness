"""Portable task 123 checks. Every byte of the input is invented here."""
import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote

from harness77 import cli, data_inventory77 as files, data_plan77 as planner, ert_module as ert, schema77
from test_metadata77 import make_md


MARK = "Canary_Ж731"
BINARY = b"ByteCanary982"
ROW = b"RowCanary772"
MEMO = b"MemoCanary631"
ERROR = "ErrCanary894"
SOURCE = "local-tis"


def attr(number, name, code, length=0, precision=0, target=0):
    return list(map(str, (number, name, MARK, MARK, code, length, precision, target)))


def metadata():
    return [
        ["MainDataContDef", "900", "10011", "7120"],
        ["TaskItem", ["1", "Торговля+Склад, редакция 9.2", "7.70.970"]],
        ["SbCnts",
         ["11", MARK, "", "", "0", ["Params", attr(101, "Единица", "B", target=12),
                                     attr(102, "Цена", "N", 10, 2) + ["1"]]],
         ["12", "Единицы", "", "", "11", ["Params"]],
         ["13", "Склады", "", "", "0", ["Params"]]],
        ["Documents", ["21", "Продажа", "", "", ["Head Fields"]],
         ["22", "Возврат", "", "", ["Head Fields", attr(201, "Основание", "O", target=21),
                                     attr(202, "Склад", "B", target=13)],
          ["Table Fields", attr(203, "Товар", "B", target=11), attr(204, "Ед", "B", target=12),
           attr(205, "Количество", "N", 12, 3), attr(206, MARK, "S", 64),
           attr(207, "Ссылка", "B"), attr(208, "Вид", "E", target=41)]]],
        ["GenJrnlFldDef", attr(209, "Пояснение", "S", 25)],
        ["Registers",
         ["31", "Остатки", "", "", "0", ["Props", attr(301, "Товар", "B", target=11)],
          ["Figures", attr(302, "Количество", "N", 12, 3)], ["Flds", attr(303, "Срок", "D")]],
         ["32", "Обороты", "", "", "1", ["Figures", attr(304, "Сумма", "N", 14, 2)]]],
        ["Consts", attr(401, "Описание", "S", 12)],
        ["EnumList", ["41", "Виды", "", "", ["EnumVal", ["421", "Вид1", "", ""]]]],
        ["CRC", "1234"]]


def tables():
    return {
        "1SUSERS": ["ID"], "1SJOURN": ["IDDOC", "SP209:Пояснение:C:25:0"],
        "1SCONST": ["ID", "OBJID", "DATE::D:8:0", "VALUE::C:80:0"],
        "SC11": ["ID", "DESCR::C:32:0", "SP101:Единица:C:9:0:Params:B:12"],
        "SC12": ["ID", "PARENTEXT"], "SC13": ["ID", "PARENTID"],
        "DH21": ["IDDOC"], "DH22": ["IDDOC", "SP201:Основание:C:9:0", "SP202:Склад:C:9:0"],
        "DT22": ["IDDOC", "LINENO::N:4:0", "SP203:Товар:C:9:0:Table Fields:B:11", "SP204:Ед:C:9:0",
                 "SP205:Количество:N:12:3", f"SP206:{MARK}:C:64:0", "SP207:Ссылка:C:13:0",
                 "SP208:Вид:C:9:0"],
        "RA31": ["IDDOC", "SP301:Товар:C:9:0", "SP302:Количество:N:12:3", "SP303:Срок:D:8:0"],
        "RG31": ["PERIOD::D:8:0", "SP301:Товар:C:9:0", "SP302:Количество:N:12:3"],
        "RA32": ["IDDOC", "SP304:Сумма:N:14:2"]}


def write_source(root, tree=None, specs=None, reverse=False, md_bytes=None):
    root.mkdir(exist_ok=True)
    (root / "1Cv7.MD").write_bytes(md_bytes or make_md(schema77.stream_text(tree or metadata())))
    specs = specs or tables()
    lines = ["D=DDV7120|"]
    boundaries = {}
    for table, cols in sorted(specs.items(), reverse=reverse):
        lines.append("T=" + table + ("|" + MARK + "|B|11|" if table == "SC11" else "|"))
        descriptors = bytearray()
        width = 1
        definitions = []
        for raw in cols:
            parts = raw.split(":") if ":" in raw else [raw, "", "C", "9", "0"]
            name, _, code, length, scale = parts[:5]
            definitions.append("F=" + "|".join(parts) + "|")
            field = bytearray(32)
            field[:len(name)] = name.encode("ascii")
            field[11], field[16], field[17] = ord(code), int(length), int(scale)
            descriptors.extend(field)
            width += int(length)
        lines.extend(sorted(definitions, reverse=reverse))
        if table == "SC11":
            lines.append("I=BY_ID|ID|")
        header = bytearray(32)
        header[0] = 3
        end = boundaries[table + ".DBF"] = 33 + len(descriptors)
        struct.pack_into("<IHH", header, 4, 1, end, width)
        body = (b"*" + ROW + b"\0" + BINARY)[:width].ljust(width)
        (root / (table + ".DBF")).write_bytes(header + descriptors + b"\r" + body + b"\x1a")
    (root / "1Cv7.DD").write_text("\n".join(lines), "cp1251")
    if "DT22" in specs:
        for suffix in ("FPT", "DBT", "CDX"):
            (root / ("DT22." + suffix)).write_bytes(MEMO)
    return boundaries


def make_policy(inv):
    roles = dict(document="O22", basis="DH22.SP201", warehouse="DH22.SP202",
                 item="DT22.SP203", unit="DT22.SP204", register="R31")
    policy = dict(version=1, profile="model", schema=inv["schema"], roots=["O22", "C401", "R32"],
                  exclude=["1SUSERS"], budget=15, opening=["R31", "B11", "O21"],
                  period=dict(from_inclusive="2025-01-01", to_exclusive="2025-02-01"),
                  dates={"DH22.SP201": "2024-12-30"}, rules=[])
    policy["return"] = roles
    policy["exclude"].extend(k for k, obj in inv["objects"].items() if obj.get("exclude_only"))
    for key, field in inv["fields"].items():
        semantic = field["semantic"]
        if field["object"] == "1SUSERS":
            args = dict(op="exclude")
        elif semantic == "reference":
            args = dict(op="map", empty="required" if field.get("required") or key in roles.values() else "preserve",
                        targets=field["targets"])
        elif semantic == "number":
            args = dict(op="generate", min=1, max=100)
        elif semantic == "date":
            args = dict(op="generate", min="2025-01-01", max="2025-01-31")
        else:
            args = dict(op={"text": "clear", "empty": "clear", "key": "new_key",
                            "container": "dispatch", "flag": "synthetic"}[semantic])
        policy["rules"].append(dict(field=key, **args))
    return policy


def read(path):
    return json.loads(path.read_text("utf-8"))


class PlanTests(unittest.TestCase):
    def setUp(self):
        # verify_package77 runs a copy of the tests from an unrelated cwd.
        local = Path(__file__).resolve().parents[1] / ".local"
        local.mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=local, prefix=MARK)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "source"
        self.bounds = write_source(self.root)
        self.inv = files.inventory(self.root)[0]
        self.policy = make_policy(self.inv)
        self.path = self.home / "policy.json"
        self.number = 0

    def configure(self, policy=None, root=None):
        policy = self.policy if policy is None else policy
        self.path.write_text(json.dumps(policy), "utf-8")
        self.sources = {SOURCE: dict(root=str(root or self.root), closed=True, profile="model",
                                     approved=planner.policy_digest(policy))}
        self.number += 1
        self.dest = self.home / f"result{self.number}"
        return dict(source_id=SOURCE, policy=self.path, sources=self.sources, output=self.dest)

    def run_plan(self, policy=None, *, code=2, preview=True, options=None):
        status = planner.build_plan(**(options or self.configure(policy)))
        self.assertTrue((self.dest / "plan.local.json").is_file(), status)
        self.plan = read(self.dest / "plan.local.json")
        self.assertEqual(status, dict(ready=code == 0, exit_code=code, preview_allowed=preview,
                                      release_granted=False, platform_checked=False), self.plan["conflicts"])
        for k, v in status.items():
            self.assertEqual(self.plan[k], v)
        self.assertEqual((self.dest / "schema.preview.json").exists(), preview)
        self.assertEqual({f.name for f in self.dest.iterdir()},
                         {"plan.local.json", "inventory.local.json"} | ({"schema.preview.json"} if preview else set()))
        return self.plan

    def test_complete_decisions_and_canonical_order(self):
        plan = self.run_plan(code=0)
        first = {f.name: f.read_bytes() for f in self.dest.iterdir()}
        inv = read(self.dest / "inventory.local.json")
        self.assertEqual(inv["fields"]["SC11.SP101"]["number"], 101)
        self.assertEqual(inv["fields"]["SC11.SP101"]["kind"], 12)
        self.assertEqual(inv["fields"]["1SCONST.VALUE#102"]["role"], "periodic")
        self.assertEqual(inv["fields"]["1SCONST.VALUE#401"]["role"], "constant")
        self.assertEqual(inv["dependencies"]["DT22.SP207"], ["B11", "B12", "B13"])
        self.assertEqual(inv["fields"]["1SJOURN.SP209"]["role"], "GenJrnlFldDef")
        self.assertEqual(plan["unclassified_fields"], 0)
        for group, decisions in plan["decisions"].items():
            self.assertEqual(set(decisions), set(inv[group]))
            for decision in decisions.values():
                self.assertEqual(decision["version"], 1)
                self.assertTrue(decision["reason"])
                self.assertNotEqual(decision["op"], "block")
        self.assertEqual(plan["decisions"]["files"]["DT22.FPT"]["op"], "exclude")
        self.assertEqual(plan["decisions"]["fields"]["1SUSERS.ID"]["op"], "exclude")
        tree = metadata()
        tree[2][1:] = reversed(tree[2][1:])
        tree[3][2][-1][1:] = reversed(tree[3][2][-1][1:])
        other = self.home / "second"
        write_source(other, tree, reverse=True)
        self.policy["rules"].reverse()
        self.policy["roots"].reverse()
        self.run_plan(code=0, options=self.configure(root=other))
        self.assertEqual(first, {f.name: f.read_bytes() for f in self.dest.iterdir()})

    def traced(self, **kwargs):
        """Observe actual OS calls below the adapter. Reject all other source reads."""
        from harness77 import tis77
        raw_open, raw_read, io_open = os.open, os.read, io.open
        paths, ranges = {}, {}
        forbidden = []
        self.md_reads = []
        self.dbf_reads = {}

        def tracked_open(path, flags, *args, **opts):
            fd = raw_open(path, flags, *args, **opts)
            paths[fd] = Path(path)
            if Path(path).suffix.upper() in (".CDX", ".DBT", ".FPT"):
                forbidden.append(path)
            return fd

        def tracked_read(fd, size):
            path = paths[fd]
            offset = os.lseek(fd, 0, os.SEEK_CUR)
            data = raw_read(fd, size)
            if path == self.root / "1Cv7.MD":
                self.md_reads.append((offset, data))
            if path.parent == self.root and path.name in self.bounds:
                ranges.setdefault(path.name, []).append((offset, size))
                self.dbf_reads.setdefault(path.name, []).append((offset, data))
                if offset + size > self.bounds[path.name] or size not in (1, 31, 32):
                    forbidden.append((path, offset, size))
            return data

        def guarded(path, *args, **opts):
            if isinstance(path, (str, Path)) and Path(path).parent == self.root:
                forbidden.append(path)
                raise AssertionError("buffered read")
            return io_open(path, *args, **opts)

        with ExitStack() as stack:
            stack.enter_context(patch("os.open", tracked_open))
            stack.enter_context(patch("os.read", tracked_read))
            stack.enter_context(patch("io.open", guarded))
            stack.enter_context(patch("builtins.open", guarded))
            mocks = [stack.enter_context(patch.object(tis77, attr, side_effect=AssertionError))
                     for attr in ("_inventory", "_dbf", "snapshot", "qualify", "execute", "sha256_file")]
            self.run_plan(**kwargs)
            for mock in mocks:
                mock.assert_not_called()
        self.assertEqual(forbidden, [])
        return ranges

    def test_os_read_boundaries(self):
        ranges = self.traced(code=0)
        self.assertEqual(ranges.keys(), self.bounds.keys())
        for name, end in self.bounds.items():
            expected = [(0, 32)]
            for i in range(32, end - 1, 32):
                expected.extend([(i, 1), (i + 1, 31)])
            self.assertEqual(ranges[name], expected + [(end - 1, 1)])
        before = self.plan
        path = self.root / "DT22.DBF"
        with path.open("r+b") as stream:
            stream.seek(self.bounds[path.name])
            stream.write(b" " + b"Z" * 32)
        self.assertEqual(before, self.run_plan(code=0))

    def test_os_read_early_terminator_with_matching_dd_and_file_size(self):
        path = self.root / "SC13.DBF"
        header = bytearray(path.read_bytes()[:64])
        self.assertEqual(self.bounds[path.name], 97)
        struct.pack_into("<IHH", header, 4, 2, 97, 19)
        for offset in (64, 32):
            with self.subTest(terminator=offset):
                body = (b"*" + ROW + BINARY).ljust(134 - offset)
                path.write_bytes(header[:offset] + b"\r" + body)
                self.assertEqual(path.stat().st_size, 135)
                self.bounds[path.name] = offset + 1
                ranges = self.traced(preview=False)
                self.assertEqual(ranges[path.name][-1], (offset, 1))
                self.assertEqual(b"".join(data for _, data in self.dbf_reads[path.name]),
                                 header[:offset] + b"\r")
                self.assertEqual(self.plan["conflicts"], ["dbf_early_terminator"])

    def test_cfb_only_declared_metadata_ranges_and_disjoint_streams(self):
        path = self.root / "1Cv7.MD"
        for mini in (True, False):
            tree = metadata()
            if not mini:
                tree[2][1][2] = "x" * 4500  # long comment switches the stream to FAT
            source = ert.CompoundFile(make_md(schema77.stream_text(tree)))
            unit = 64 if mini else 512
            module = BINARY.ljust(64 if mini else 4096, b"x")
            raw = source.rebuild({1: module})
            # The synthetic writer allocates contiguous sectors, module before MD.
            cfb = ert.CompoundFile(raw)
            root, other, main = cfb.directory_entries[:3]
            self.assertEqual(main.size < 4096, mini)
            base = (root.start_sector + 1) * 512 if mini else 512
            start = base + main.start_sector * unit
            module_start = base + other.start_sector * unit
            self.assertEqual(raw[module_start:module_start + len(module)], module)
            self.assertEqual(raw[start:start + main.size], ert.encode_dialog(schema77.stream_text(tree)))
            table = (struct.unpack_from("<I", raw, 0x3C if mini else 0x4C)[0] + 1) * 512
            last = main.start_sector + (main.size - 1) // unit
            other_last = other.start_sector + (other.size - 1) // unit
            for damage in ("none", "extend", "overlap", "short", "cycle", "directory", "mini_fat"):
                with self.subTest(mini=mini, damage=damage):
                    broken = bytearray(raw)
                    if damage == "extend":
                        struct.pack_into("<I", broken, table + 4 * last, other.start_sector)
                    elif damage == "overlap":
                        struct.pack_into("<I", broken, table + 4 * (last - 1), other_last)
                    elif damage == "short":
                        struct.pack_into("<I", broken, table + 4 * (last - 1), ert.ENDOFCHAIN)
                    elif damage == "cycle":
                        struct.pack_into("<I", broken, table + 4 * last, main.start_sector)
                    elif damage == "directory":
                        fat = (struct.unpack_from("<I", raw, 0x4C)[0] + 1) * 512
                        directory = struct.unpack_from("<I", raw, 0x30)[0]
                        struct.pack_into("<I", broken, fat + 4 * directory,
                                         root.start_sector if mini else other.start_sector)
                    elif damage == "mini_fat":
                        struct.pack_into("<II", broken, 0x3C, root.start_sector if mini else other.start_sector,
                                         ((root.size if mini else other.size) + 511) // 512)
                    path.write_bytes(broken)
                    valid = damage == "none"
                    self.traced(code=0 if valid else 2, preview=valid)
                    payload = []
                    for offset, data in self.md_reads:
                        self.assertNotIn(BINARY, data)
                        self.assertTrue(offset >= module_start + len(module) or
                                        offset + len(data) <= module_start)
                        if start <= offset < start + main.size:
                            payload.append((offset, len(data)))
                    expected = [(start + i, min(unit, main.size - i)) for i in range(0, main.size, unit)]
                    self.assertEqual(payload, expected if valid else [])
                    if not valid:
                        self.assertEqual(self.plan["conflicts"], ["md_chain"])

    def test_cfb_directory_checked_before_metadata_reads(self):
        path = self.root / "1Cv7.MD"
        for mini in (True, False):
            tree = metadata()
            if not mini:
                tree[2][1][2] = "x" * 4500
            raw = make_md(schema77.stream_text(tree))
            cfb = ert.CompoundFile(raw)
            root, other, main, tail = cfb.directory_entries[:4]
            self.assertEqual(main.size < 4096, mini)
            self.assertEqual(struct.unpack_from("<I", other.raw, 72)[0], main.entry_id)
            directory = (struct.unpack_from("<I", raw, 0x30)[0] + 1) * 512
            start = ((root.start_sector + 1) * 512 + main.start_sector * 64 if mini
                     else (main.start_sector + 1) * 512)
            self.assertEqual(raw[start:start + main.size], ert.encode_dialog(schema77.stream_text(tree)))
            # The fixture has one sibling chain: other -> main -> tail.
            for reason, entry, offset, target in (
                    ("unreachable", other, 72, tail.entry_id),
                    ("cycle", tail, 72, other.entry_id),
                    ("two_parents", other, 68, main.entry_id),
                    ("out_of_range", main, 68, len(cfb.directory_entries)),
                    ("stream_child", other, 76, main.entry_id),
                    ("root_sibling", root, 68, main.entry_id)):
                with self.subTest(mini=mini, reason=reason):
                    broken = bytearray(raw)
                    struct.pack_into("<I", broken, directory + 128 * entry.entry_id + offset, target)
                    path.write_bytes(broken)
                    self.assertEqual(self.traced(preview=False), {})
                    self.assertEqual(self.plan["conflicts"], ["md_directory"])
                    for pos, data in self.md_reads:
                        self.assertTrue(pos + len(data) <= start or pos >= start + main.size)

    def test_tis_schema_binding_from_selected_stream(self):
        from harness77 import metadata77, tis77
        from test_schema77 import fixture

        self.root = self.home / "tis-synthetic"
        specs = {"SC133": ["ID"], "1SUSERS": ["ID"], "1SJOURN": ["IDDOC"], "DH238": ["IDDOC"],
                 "DT238": ["IDDOC", "LINENO::N:4:0", "SP240:Количество:N:12:3", "SP241:МаркаBase64:C:191:0"]}
        self.bounds = write_source(self.root, specs=specs, md_bytes=fixture())
        # Exercise the existing handlers on the same selected MD and synthetic DD.
        path = self.root / "1Cv7.MD"
        stamp = files.identity(files.checked(path))
        with files.opened(path, stamp) as fd:
            selected = metadata77.Metadata.of_ert(files._MainStream(fd, stamp[2]))
        expected, column, length = tis77._tables(selected)
        self.assertEqual((column, length), ("SP241", 191))
        inv = files.inventory(self.root)[0]
        self.assertEqual(set(inv["tables"]), set(expected) | {"1SUSERS"})
        self.assertEqual(inv["fields"]["DT238." + column]["size"], length)
        dd = self.root / "1Cv7.DD"
        original = dd.read_text("cp1251")
        self.assertTrue(tis77._dd_field(tis77._dictionary(original)["DT238"], column, length))
        policy = make_policy(inv)
        policy.update(roots=["B133", "O238"], opening=[], dates={})
        policy["return"] = None
        self.traced(policy=policy, code=0)
        wrong = original.replace("|191|", "|190|")
        self.assertFalse(tis77._dd_field(tis77._dictionary(wrong)["DT238"], column, length))
        dd.write_text(wrong, "cp1251")
        self.assertEqual(self.traced(policy=policy, preview=False), {})
        self.assertEqual(self.plan["conflicts"], ["md_dd_field"])

    def test_os_read_forged_sizes_stop_at_fixed_header(self):
        path = self.root / "DT22.DBF"
        raw = path.read_bytes()
        end = self.bounds[path.name]
        width = struct.unpack_from("<H", raw, 10)[0]
        for bad_offset, bad_width, extra in ((end + 32, width, 32), (end - 32, width, -32),
                                              (end + 1, width, 1), (end, width + 1, 1),
                                              (33 + 256 * 32, width, (256 - 8) * 32)):
            with self.subTest(offset=bad_offset, width=bad_width):
                data = bytearray(raw + b"x" * extra if extra > 0 else raw[:extra])
                struct.pack_into("<HH", data, 8, bad_offset, bad_width)
                path.write_bytes(data)
                ranges = self.traced(preview=False)
                self.assertEqual(ranges[path.name], [(0, 32)])
                self.assertIn("dbf_header", self.plan["conflicts"])

    def test_truncated_and_bad_descriptors(self):
        path = self.root / "DT22.DBF"
        raw = path.read_bytes()
        end = self.bounds[path.name]
        for index, bad, last in (
                ("short", raw[:24], (0, 32)), ("truncated", raw[:end - 2], (0, 32)),
                ("version", b"\x83" + raw[1:], (0, 32)),
                ("terminator", raw[:end - 1] + b"!" + raw[end:], (end - 1, 1)),
                ("type", raw[:43] + b"N" + raw[44:], (33, 31)),
                ("size", raw[:48] + b"\x08" + raw[49:], (33, 31)),
                ("precision", raw[:49] + b"\x01" + raw[50:], (33, 31)),
                ("duplicate", raw[:64] + raw[32:64] + raw[96:], (65, 31)),
                ("name", raw[:32] + b"X" + raw[33:], (33, 31))):
            with self.subTest(index=index):
                path.write_bytes(bad)
                ranges = self.traced(preview=False)
                self.assertEqual(ranges[path.name][-1], last)

    def test_md_dd_disagreements(self):
        path = self.root / "1Cv7.DD"
        text = path.read_text("cp1251")
        for source, new in (("DDV7120", "DDV7100"), ("|B|11|", "|O|11|"), ("|B|11|", "|B|13|"),
                            ("T=SC13|", "T=SC13|Единицы|"), ("T=DH21|", "T=DH21|Возврат|"),
                            ("F=ID|", "F=\u0406D|"),  # Cyrillic letter in a physical name
                            ("|Params|B|12|", "|Params|B|11|"), ("|Params|B|12|", "|Head Fields|B|12|"),
                            ("SP205", "SP999"), ("Количество|N|12|3", "Количество|N|12|2"),
                            ("Количество|N|12|3", "Количество|N|11|3"),
                            ("Пояснение|C", "Пояснение|X"),
                            ("VALUE||C|80", "VALUE||C|5"),
                            ("BY_ID|ID", "BY_ID|BAD"), ("T=SC13|", "T=SC13|\nT=SC13|"),
                            ("F=ID||C|9|0|", "F=ID||C|9|0|\nF=ID||C|9|0|"),
                            ("F=SP205|Количество|N|12|3|", ""), ("T=DH21|", "T=DH23|"),
                            ("T=SC13|", "T=SC13|\nF=UNKNOWN||C|9|0|")):
            with self.subTest(source=source, replacement=new):
                self.assertIn(source, text)
                path.write_text(text.replace(source, new), "cp1251")
                self.assertEqual(self.traced(preview=False), {})

    def test_md_unknown_and_duplicate_definitions(self):
        for index, value in ((0, "101"), (4, "U"), (4, "X"), (7, "13"), (7, "99")):
            with self.subTest(index=index, value=value):
                tree = metadata()
                tree[3][2][-1][1][index] = value
                (self.root / "1Cv7.MD").write_bytes(make_md(schema77.stream_text(tree)))
                self.run_plan(preview=False)
        for mutation in ("role", "object", "duplicate", "section", "container", "owner", "version", "missing"):
            tree = metadata()
            if mutation == "role":
                tree[3][2][-1][0] = "Params"
            elif mutation == "object":
                tree[2][1][0] = "12"
            elif mutation == "duplicate":
                tree[3][2][-1].append(deepcopy(tree[3][2][-1][1]))
            elif mutation == "section":
                tree.append(["Documents"])
            elif mutation == "container":
                tree.append(["CustomBlob", ["500", MARK]])
            elif mutation == "owner":
                tree[2][2][4] = "99"
            elif mutation == "version":
                tree[0][3] = "7000"
            else:
                tree[3][2][-1].pop()
            with self.subTest(mutation=mutation):
                (self.root / "1Cv7.MD").write_bytes(make_md(schema77.stream_text(tree)))
                self.run_plan(preview=False)

    def test_added_field_and_extra_file(self):
        tree = metadata()
        tree[3][2][-1].append(attr(299, "Новое", "S", 42))
        specs = tables()
        specs["DT22"].append("SP299:Новое:C:42:0")
        write_source(self.root, tree, specs)
        plan = self.run_plan()
        self.assertEqual(plan["unclassified_fields"], 1)
        self.assertEqual(plan["decisions"]["fields"]["DT22.SP299"]["reason"], "missing_rule")
        self.assertIn("schema_changed", plan["conflicts"])
        write_source(self.root)
        (self.root / "1Cv7.ORD").write_bytes(b"")
        self.assertIn("schema_changed", self.run_plan()["conflicts"])
        (self.root / "foreign.dll").write_bytes(BINARY)
        with patch.object(files, "read_exact") as adapter:
            self.assertIn("unknown_file", self.run_plan(preview=False)["conflicts"])
            adapter.assert_not_called()

    def test_refers_exact_shape_and_nested_unknown_containers(self):
        wrapper = ["510", "", "", "", ["Refers"]]
        tree = metadata()
        tree[3][2].append(wrapper)
        write_source(self.root, tree)
        inv = files.inventory(self.root)[0]
        self.assertEqual(inv["objects"]["O22"]["refers_id"], 510)
        self.assertIn("schema_changed", self.run_plan()["conflicts"])
        self.run_plan(make_policy(inv), code=0)
        unknown = attr(511, MARK, "U")
        for extra in (["CustomBlob", ["Refers"], unknown], ["CustomBlob", "", "", "", ["Refers"]],
                      wrapper + [unknown], wrapper[:-1] + [["Refers", unknown]], ["Form", unknown],
                      ["101", "", "", "", ["Refers"]], ["Refers"], []):
            with self.subTest(container=extra[:1]):
                tree = metadata()
                tree[3][2].append(extra)
                write_source(self.root, tree)
                self.assertEqual(self.traced(preview=False), {})
        for section in ("CRC", "TaskItem", "EnumList", "Journalisters"):
            with self.subTest(section=section):
                tree = metadata()
                if section == "Journalisters":
                    tree.append([section, ["512", MARK, "", "", ["Form", unknown]]])
                else:
                    target = {"CRC": tree[-1], "TaskItem": tree[1][1], "EnumList": tree[7][1][-1][1]}
                    target[section].append(unknown)
                write_source(self.root, tree)
                self.assertIn("md_container", self.run_plan(preview=False)["conflicts"])

    def test_hierarchy_and_excluded_metadata_objects_invalidate_policy(self):
        tree = metadata()
        catalog = tree[2][3]
        catalog[5:5] = ["0"] * 6 + ["2", "1"]
        write_source(self.root, tree)
        initial = files.inventory(self.root)[0]
        policy = make_policy(initial)
        self.run_plan(policy, code=0)
        catalog[12] = "3"
        write_source(self.root, tree)
        self.assertIn("schema_changed", self.run_plan(policy)["conflicts"])
        current = read(self.dest / "inventory.local.json")
        self.assertNotEqual(current["schema"], initial["schema"])
        self.assertEqual(current["objects"]["B13"]["levels"], 3)
        self.assertEqual(current["objects"]["B13"]["edit"], "both")
        specs = tables()
        specs["SC13"].remove("PARENTID")
        write_source(self.root, tree, specs)
        self.assertIn("column_set", self.run_plan(preview=False)["conflicts"])
        for section in ("Journalisters", "ReportList", "CalcVars"):
            with self.subTest(section=section):
                tree = metadata()
                tree.append([section, ["512", MARK, "", "", ["Form"]]])
                write_source(self.root, tree)
                key = section + ":512"
                bad = self.run_plan()
                self.assertIn("schema_changed", bad["conflicts"])
                self.assertEqual(bad["decisions"]["objects"][key]["op"], "block")
                policy = make_policy(files.inventory(self.root)[0])
                good = self.run_plan(policy, code=0)
                self.assertEqual(good["decisions"]["objects"][key]["op"], "exclude")
                self.assert_clean((self.dest / "schema.preview.json").read_text("utf-8"))
                policy["exclude"].remove(key)
                policy["roots"].append(key)
                self.assertIn("exclusion_required", self.run_plan(policy)["conflicts"])

    def test_enum_order_invalidates_approved_schema(self):
        tree = metadata()
        values = tree[7][1][-1]
        values.append(["422", "Вид2", "", ""])
        write_source(self.root, tree)
        initial = files.inventory(self.root)[0]
        policy = make_policy(initial)
        self.run_plan(policy, code=0)
        values[1:] = reversed(values[1:])
        write_source(self.root, tree)
        self.assertIn("schema_changed", self.run_plan(policy)["conflicts"])
        current = read(self.dest / "inventory.local.json")
        self.assertNotEqual(initial["schema"], current["schema"])
        before, after = (item["objects"]["E41"] for item in (initial, current))
        self.assertEqual(before["values"], after["values"])
        self.assertEqual(before["value_order"], [421, 422])
        self.assertEqual(after["value_order"], [422, 421])
        self.run_plan(make_policy(files.inventory(self.root)[0]), code=0)

    def test_journal_dbf_physical_names(self):
        self.assertTrue(all(1 <= len(name) <= 10 for name in files._SYSTEM))
        specs = tables()
        specs["1SJOURN"].extend(["DATE::D:8:0", "DOCNO::C:23:0"])
        write_source(self.root, specs=specs)
        inv = files.inventory(self.root)[0]
        self.assertEqual(inv["fields"]["1SJOURN.DATE"]["semantic"], "date")
        self.assertEqual(inv["fields"]["1SJOURN.DOCNO"]["size"], 23)
        self.run_plan(make_policy(inv), code=0)
        dd = self.root / "1Cv7.DD"
        original = dd.read_text("cp1251")
        for bad, reason in (("DATE_TIME_IDDOC", "dd_name"), ("DATE_TIME_", "column_set")):
            with self.subTest(name=bad):
                dd.write_text(original.replace("F=DOCNO|", f"F={bad}|"), "cp1251")
                self.assertEqual(self.traced(preview=False), {})
                self.assertEqual(self.plan["conflicts"], [reason])

    def rule(self, policy, key):
        return next(rule for rule in policy["rules"] if rule["field"] == key)

    def test_policy_coverage_and_approval(self):
        original = self.run_plan(code=0)
        options = self.configure()
        self.policy["version"] = 2
        self.path.write_text(json.dumps(self.policy), "utf-8")
        self.assertIn("unapproved_policy", self.run_plan(options=options)["conflicts"])
        updated = self.run_plan(code=0)
        self.assertNotEqual(original["policy_digest"], updated["policy_digest"])
        self.assertEqual(updated["decisions"]["fields"]["SC11.ID"]["version"], 2)
        for case in ("missing", "duplicate", "unknown", "exclude", "wrong", "extra", "bounds", "date"):
            policy = deepcopy(self.policy)
            rule = self.rule(policy, "SC11.DESCR")
            if case == "missing":
                policy["rules"].remove(rule)
            elif case == "duplicate":
                policy["rules"].append(dict(rule, op="synthetic"))
            elif case == "unknown":
                policy["rules"].append(dict(rule, field="SC11.SP777"))
            elif case == "exclude":
                self.rule(policy, "1SUSERS.ID")["op"] = "new_key"
            elif case == "wrong":
                rule["op"] = "map"
            elif case == "extra":
                policy["recipient"] = ERROR
            elif case == "bounds":
                self.rule(policy, "DT22.LINENO")["max"] = 10000
            else:
                self.rule(policy, "RA31.SP303")["min"] = "2025-02-30"
            with self.subTest(case=case):
                blocked = self.run_plan(policy)
                self.assertTrue(blocked["conflicts"])
                if case in ("missing", "duplicate"):
                    self.assertEqual(blocked["unclassified_fields"], 1)
                    self.assertEqual(blocked["decisions"]["fields"]["SC11.DESCR"]["op"], "block")

    def test_destination_and_client_values(self):
        policy = deepcopy(self.policy)
        rule = self.rule(policy, "DT22.SP205")
        rule.clear()
        rule.update(field="DT22.SP205", op="keep")
        self.assertIn("exact_forbidden", self.run_plan(policy)["conflicts"])
        policy["profile"] = "local"
        self.assertIn("destination_changed", self.run_plan(policy)["conflicts"])
        options = self.configure(policy)
        self.sources[SOURCE]["profile"] = "local"
        self.assertEqual(self.run_plan(options=options, code=0)["profile"], "local")
        self.rule(policy, "DT22.SP206")["op"] = "keep"
        options = self.configure(policy)
        self.sources[SOURCE]["profile"] = "local"
        self.assertIn("incompatible_operation", self.run_plan(options=options)["conflicts"])

    def test_rules_are_not_code(self):
        for extra in ({"op": "eval"}, {"op": "__import__('os')"}, {"path": str(self.home)},
                      {"recipient": "model"}, {"expression": "1+2"}, {"input": "client"},
                      {"op": "synthetic", "value": ERROR}):
            with self.subTest(extra=extra):
                policy = deepcopy(self.policy)
                self.rule(policy, "SC11.DESCR").update(extra)
                self.assertEqual(self.run_plan(policy)["unclassified_fields"], 1)
                self.assertNotIn(ERROR, json.dumps(self.plan))
        options = self.configure()
        self.path.write_text('{"version":1,' + json.dumps(self.policy)[1:], "utf-8")
        self.assertIn("duplicate_key", self.run_plan(options=options)["conflicts"])

    def test_calculation_and_cycle(self):
        tree, specs = metadata(), tables()
        for n in range(250, 253):
            tree[3][2][-1].append(attr(n, f"Сумма{n}", "N", 12, 3))
            specs["DT22"].append(f"SP{n}:Сумма{n}:N:12:3")
        write_source(self.root, tree, specs)
        policy = make_policy(files.inventory(self.root)[0])

        def total(key, *inputs):
            rule = self.rule(policy, key)
            rule.clear()
            rule.update(field=key, op="sum", inputs=list(inputs))

        total("DT22.SP250", "DT22.SP251", "DT22.SP252")
        self.run_plan(policy, code=0)
        total("DT22.SP251", "DT22.SP250", "DT22.SP252")
        self.assertIn("calculation_cycle", self.run_plan(policy)["conflicts"])
        total("DT22.SP251", "RA31.SP302", "DT22.SP252")
        self.assertIn("calculation", self.run_plan(policy)["conflicts"])

    def test_sum_capacity_scaled_signed_and_transitive(self):
        tree, specs = metadata(), tables()
        for n in range(250, 257):
            scale = 0 if n < 254 else 2
            tree[3][2][-1].append(attr(n, f"Сумма{n}", "N", 4, scale))
            specs["DT22"].append(f"SP{n}:Сумма{n}:N:4:{scale}")
        write_source(self.root, tree, specs)
        policy = make_policy(files.inventory(self.root)[0])
        for result, left, right in ((252, 250, 251), (253, 252, 251), (256, 254, 255)):
            rule = self.rule(policy, f"DT22.SP{result}")
            rule.clear()
            rule.update(field=f"DT22.SP{result}", op="sum", inputs=[f"DT22.SP{left}", f"DT22.SP{right}"])
        for low, high, blocked in ((1, 3333, set()), (6000, 7000, {252, 253}), (1, 4000, {253}),
                                   (-333, 0, set()), (-334, 0, {253}), (-700, -600, {252, 253})):
            with self.subTest(low=low, high=high):
                for n in (250, 251):
                    self.rule(policy, f"DT22.SP{n}").update(min=low, max=high)
                plan = self.run_plan(policy, code=2 if blocked else 0)
                self.assertEqual(plan["unclassified_fields"], len(blocked))
                decisions = plan["decisions"]["fields"]
                for n in blocked:
                    self.assertEqual(decisions[f"DT22.SP{n}"]["op"], "block")
                if blocked:
                    self.assertIn("calculation_range", plan["conflicts"])
        for n in (250, 251):
            self.rule(policy, f"DT22.SP{n}").update(min=1, max=10)
        self.rule(policy, "DT22.SP254").update(min=899, max=900)
        self.assertIn("calculation_range", self.run_plan(policy)["conflicts"])
        self.rule(policy, "DT22.SP254").update(min=-1, max=20)
        self.assertIn("numeric_range", self.run_plan(policy)["conflicts"])

    def test_system_references_require_registrar_header_and_periodic_owner(self):
        plan = self.run_plan(code=0)
        decisions = plan["decisions"]["fields"]
        self.assertEqual(decisions["1SJOURN.IDDOC"]["op"], "new_key")
        links = {"DH21.IDDOC": ["1SJOURN"], "DT22.IDDOC": ["O22"],
                 "RA31.IDDOC": ["O21", "O22"], "RA32.IDDOC": ["O21", "O22"],
                 "1SCONST.OBJID": ["B11"]}
        for key, targets in links.items():
            with self.subTest(field=key):
                self.assertEqual(self.inv["dependencies"][key], targets)
                self.assertEqual(decisions[key]["op"], "map")
                self.assertEqual(decisions[key]["parameters"], dict(targets=targets, empty="required"))
                policy = deepcopy(self.policy)
                self.rule(policy, key)["empty"] = "preserve"
                self.assertIn("required_link", self.run_plan(policy)["conflicts"])
                self.rule(policy, key)["op"] = "new_key"
                self.assertIn("incompatible_operation", self.run_plan(policy)["conflicts"])
        self.assertEqual(self.inv["fields"]["1SCONST.OBJID"]["owners_by_variant"],
                         {"102": "B11", "401": None})
        self.assertEqual(plan["graph"]["dependencies"]["R32"], ["O21", "O22"])
        policy = deepcopy(self.policy)
        policy.update(roots=["R32"], opening=[], dates={}, exclude=sorted(set(self.inv["objects"]) - {"R32"}))
        policy["return"] = None
        for rule in policy["rules"]:
            key = rule["field"]
            if self.inv["fields"][key]["object"] != "R32":
                rule.clear()
                rule.update(field=key, op="exclude")
        rejected = self.run_plan(policy)
        self.assertIn("excluded_target", rejected["conflicts"])
        self.assertEqual(rejected["decisions"]["fields"]["RA32.IDDOC"]["op"], "block")
        self.rule(policy, "RA32.IDDOC")["targets"] = ["O22"]
        self.assertIn("reference", self.run_plan(policy)["conflicts"])

    def test_constant_without_periodic_owner_and_missing_registrar_kind(self):
        tree = metadata()
        tree[2][1][-1].pop()
        write_source(self.root, tree)
        inv = files.inventory(self.root)[0]
        policy = make_policy(inv)
        policy["opening"].remove("B11")
        self.assertEqual(self.run_plan(policy, code=0)["decisions"]["fields"]["1SCONST.OBJID"]["op"], "clear")
        self.rule(policy, "1SCONST.OBJID")["op"] = "new_key"
        self.assertIn("incompatible_operation", self.run_plan(policy)["conflicts"])
        tree[3] = ["Documents"]
        specs = {name: cols for name, cols in tables().items() if not name.startswith(("DT", "DH"))}
        other = self.home / "nodoc"
        write_source(other, tree, specs)
        self.assertIn("missing_target", self.run_plan(options=self.configure(root=other), preview=False)["conflicts"])

    def test_graph_period_and_turnover(self):
        for day, before in (("2024-12-31", True), ("2025-01-01", False),
                            ("2025-01-31", False), ("2025-02-01", True)):
            with self.subTest(day=day):
                policy = deepcopy(self.policy)
                policy["dates"]["DH22.SP201"] = day
                policy["opening"] = ["B11", "R31"]
                plan = self.run_plan(policy, code=2 if before else 0)
                graph = plan["graph"]
                self.assertEqual(graph["required_opening"], ["B11", "O21", "R31"] if before else ["B11", "R31"])
                self.assertNotIn("R32", graph["required_opening"])
                self.assertEqual(graph["visited"], sorted(set(self.inv["objects"]) - {"1SUSERS"}))
                self.assertIn("B12", graph["dependencies"]["B11"])
                self.assertIn("B11", graph["dependencies"]["B12"])
                self.assertIn("B13", graph["dependencies"]["B13"])
                if before:
                    self.assertIn("opening_required", plan["conflicts"])
        self.policy["opening"].append("R32")
        self.assertIn("unexpected_opening", self.run_plan()["conflicts"])
        self.policy["period"]["to_exclusive"] = "2025-01-01"
        self.assertIn("period", self.run_plan()["conflicts"])

    def test_graph_blocked_links_and_budget(self):
        for key in ("O21", "B11", "B12", "B13", "R31", "E41", "1SJOURN", "1SCONST"):
            policy = deepcopy(self.policy)
            policy["exclude"].append(key)
            for field, col in self.inv["fields"].items():
                if col["object"] == key:
                    rule = self.rule(policy, field)
                    rule.clear()
                    rule.update(field=field, op="exclude")
            with self.subTest(target=key):
                self.assertIn("excluded_target", self.run_plan(policy)["conflicts"])
        for targets in ([], ["B11"], ["B11", "O21"], ["B11", "B11", "B13"]):
            policy = deepcopy(self.policy)
            self.rule(policy, "DT22.SP207")["targets"] = targets
            with self.subTest(targets=targets):
                self.assertEqual(self.run_plan(policy)["unclassified_fields"], 1)
        for role in ("basis", "warehouse", "item", "unit"):
            policy = deepcopy(self.policy)
            self.rule(policy, policy["return"][role])["empty"] = "preserve"
            self.assertIn("required_link", self.run_plan(policy)["conflicts"])
            policy["return"].pop(role)
            self.assertIn("return_roles", self.run_plan(policy)["conflicts"])
        policy = deepcopy(self.policy)
        policy["return"]["register"] = "R32"
        self.assertIn("return_scope", self.run_plan(policy)["conflicts"])
        policy = deepcopy(self.policy)
        policy["budget"] = 2
        self.assertIn("budget_exhausted", self.run_plan(policy)["conflicts"])
        self.assertEqual(len(self.plan["graph"]["visited"]), 2)

    def test_snapshot_changed_or_busy(self):
        original = files._dbf

        def changed(path, expected, columns):
            header = original(path, expected, columns)
            if path.name == "DT22.DBF":
                memo = self.root / "DT22.FPT"
                memo.write_bytes(MEMO + b"x")
            return header

        with patch.object(files, "_dbf", changed):
            self.assertIn("snapshot_changed", self.run_plan(preview=False)["conflicts"])
        with patch.object(files, "_dbf", side_effect=PermissionError(ERROR)):
            self.assertIn("source_unavailable", self.run_plan(preview=False)["conflicts"])
        options = self.configure()
        self.sources[SOURCE]["closed"] = False
        with patch.object(files, "read_exact") as reader:
            self.assertEqual(planner.build_plan(**options)["exit_code"], 2)
            reader.assert_not_called()
        options = self.configure()
        other = self.home / "replacement"
        write_source(other)

        def swap(stage):
            if stage == "checking_rules":
                (other / "SC11.DBF").replace(self.root / "SC11.DBF")

        self.run_plan(options=dict(options, progress=swap), preview=False)
        self.assertIn("snapshot_changed", self.plan["conflicts"])

    def test_output_paths_and_source_selection(self):
        options = self.configure()
        ok = planner.build_plan(**options)
        self.assertEqual(ok["exit_code"], 0)
        original = {f.name: f.read_bytes() for f in self.dest.iterdir()}
        for change in (dict(output=self.dest), dict(output=self.root), dict(output=self.home),
                       dict(output=self.root / "output"), dict(output=self.home / "not-there" / ".." / "new"),
                       dict(policy=self.root / "DT22.DBF"), dict(source_id=str(self.root)), dict(source_id="missing")):
            with self.subTest(keys=list(change)), patch.object(planner, "inventory") as scan:
                self.assertEqual(planner.build_plan(**(options | change))["exit_code"], 2)
                scan.assert_not_called()
        self.assertEqual({f.name: f.read_bytes() for f in self.dest.iterdir()}, original)
        self.assertFalse((self.root / "output").exists())

    def test_private_checkout_paths_never_write_into_distribution(self):
        base = Path(__file__).resolve().parents[1]
        self.assertTrue(self.home.is_relative_to(base / ".local"))
        folders = ("docs", "tests", "src", "examples", "scripts")
        checkout = base
        if not (checkout / "MANIFEST.in").is_file():
            # Installed tests have no source checkout. Exercise the installed
            # CLI's manifest lookup with a disposable distribution tree.
            checkout = self.home / "checkout"
            checkout.mkdir()
            (checkout / "MANIFEST.in").touch()
            for folder in folders:
                (checkout / folder).mkdir()
        opts = self.configure()
        for folder in (*folders, "."):
            target = checkout / folder / "local-review-only"
            with self.subTest(folder=folder), patch.object(planner, "inventory") as scan, \
                    patch.object(Path, "mkdir") as create, patch.object(planner, "_write") as write:
                with self.assertRaisesRegex(files.Blocked, "distribution_path"):
                    planner._paths(**dict(opts, output=target))
                self.assertEqual(planner.build_plan(**dict(opts, output=target)),
                                 dict(ready=False, exit_code=2, preview_allowed=False,
                                      platform_checked=False, release_granted=False))
                scan.assert_not_called()
                create.assert_not_called()
                write.assert_not_called()
        for tail in ("docs/.local/out", "tests/.local/out", "src/harness77/out", ".local-copy/out"):
            with self.subTest(tail=tail), self.assertRaisesRegex(files.Blocked, "distribution_path"):
                planner._private_location(checkout / tail)
        planner._private_location(checkout / ".local" / "out")
        self.run_plan(options=opts, code=0)
        for path in (self.root, self.dest, self.path):
            self.assertEqual(path.relative_to(base).parts[0], ".local")

    def test_external_link_components(self):
        outside = self.home / "outside"
        outside.mkdir()
        alias = self.home / "alias"
        try:
            alias.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"symlink unavailable ({error.errno})")
        real = outside / "snapshot"
        write_source(real)
        with patch.object(files, "read_exact") as adapter:
            opts = self.configure(root=alias / "snapshot")
            self.assertEqual(planner.build_plan(**opts)["exit_code"], 2)
            opts = self.configure()
            self.assertEqual(planner.build_plan(**dict(opts, output=alias / "out"))["exit_code"], 2)
            self.assertFalse((outside / "out").exists())
            (self.root / "SC11.CDX").symlink_to(real / "DT22.FPT")
            self.assertIn("link", self.run_plan(preview=False)["conflicts"])
            adapter.assert_not_called()

    def test_reparse_component_and_hardlink(self):
        # Cover the Windows reparse flag even on a host with no symlink privilege.
        from types import SimpleNamespace
        original = Path.lstat

        def reparse(path):
            result = original(path)
            if path == target:
                return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
            return result

        options = self.configure()
        for target in (self.home, self.path, self.root):
            with self.subTest(path=target.name), patch.object(Path, "lstat", reparse), \
                    patch.object(files, "read_exact") as reader:
                self.assertEqual(planner.build_plan(**options)["exit_code"], 2)
                reader.assert_not_called()
        linked = self.home / "linked.json"
        os.link(self.root / "DT22.DBF", linked)
        with patch.object(files, "read_exact") as reader:
            self.assertIn("not_regular", self.run_plan(preview=False)["conflicts"])
            reader.assert_not_called()

    def assert_clean(self, *outputs):
        from unicodedata import normalize
        for marker in (MARK, ROW.decode(), BINARY.decode(), MEMO.decode(), ERROR, "SP206", "DT22.DBF"):
            forms = {marker, quote(marker), marker.encode("unicode_escape").decode(),
                     json.dumps(marker, ensure_ascii=True)[1:-1]}
            for encoding in ("utf-8", "utf-16le", "cp1251"):
                raw = marker.encode(encoding)
                forms.update((raw.hex(), base64.b64encode(raw).decode().rstrip("="),
                              base64.urlsafe_b64encode(raw).decode().rstrip("=")))
            for output in outputs:
                folded = normalize("NFKC", output).casefold()
                for form in forms:
                    self.assertNotIn(normalize("NFKC", form).casefold(), folded)

    def test_preview_allowlist_and_independent_refusal(self):
        candidate = planner.preview(self.inv)
        self.assertTrue(planner.validate_preview(files.encode(candidate), self.inv))
        self.assert_clean(files.encode(candidate).decode())
        self.assertEqual(set(candidate), {"entities", "fields"})
        self.assertTrue(all(t in candidate["entities"] for f in candidate["fields"] for t in f["targets"]))
        for key in ("RA32.IDDOC", "DT22.IDDOC", "1SCONST.OBJID"):
            with self.subTest(key=key):
                inv = deepcopy(self.inv)
                inv["dependencies"][key] = ["B13"]
                altered = deepcopy(candidate)
                index = planner._visible(inv).index(key)
                altered["fields"][index]["targets"] = [planner._aliases(inv)["B13"]]
                with self.assertRaisesRegex(files.Blocked, "preview_link"):
                    planner.validate_preview(files.encode(altered), inv)
        for change in (dict(name=MARK), dict(comment=MARK), dict(entity="B11"), dict(type="binary"),
                       dict(size=True), dict(size=255), dict(precision=-1), dict(targets=["entity999"]),
                       dict(targets=[]), dict(targets=candidate["entities"])):
            bad = deepcopy(candidate)
            next(f for f in bad["fields"] if f["targets"]).update(change)
            with self.subTest(change=change), self.assertRaises(files.Blocked):
                planner.validate_preview(files.encode(bad), self.inv)
        for bad in (dict(candidate, path=MARK), dict(candidate, fields=candidate["fields"][:-1]),
                    dict(candidate, entities=candidate["entities"] * 2)):
            with self.assertRaises(files.Blocked):
                planner.validate_preview(files.encode(bad), self.inv)
        write = planner._write
        with patch.object(planner, "preview", return_value=dict(candidate, path=MARK)), \
                patch.object(planner, "_write", wraps=write) as writes:
            self.run_plan(code=0, preview=False)
            self.assertEqual([call.args[2] for call in writes.call_args_list],
                             ["inventory.local.json", "plan.local.json"])
        self.policy["rules"].pop()
        self.run_plan(code=2, preview=True)
        self.assert_clean((self.dest / "schema.preview.json").read_text("utf-8"))

    def test_cli_and_progress_markers(self):
        from harness77 import mcp77
        self.assertFalse(any("data_plan" in name.lower().replace("-", "_") for name in mcp77.TOOLS_BY_NAME))

        def invoke(args, expected):
            out, err = io.StringIO(), io.StringIO()
            env = {"HARNESS77_DATA_SOURCES": json.dumps(self.sources)}
            with patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
                result = cli.main(["data-plan", *args])
            self.assertEqual(result, expected)
            self.assertEqual(err.getvalue(), "")
            self.assert_clean(out.getvalue(), err.getvalue())
            status = json.loads(out.getvalue())
            self.assertEqual(set(status), {"ready", "preview_allowed", "platform_checked",
                                           "release_granted", "exit_code"})
            self.assertEqual(status["exit_code"], expected)
            self.assertFalse(status["platform_checked"] or status["release_granted"])
            return status

        def args():
            self.configure()
            return ["--source-id", SOURCE, "--policy", str(self.path), "--output", str(self.dest)]

        self.assertTrue(invoke(args(), 0)["preview_allowed"])
        self.assert_clean((self.dest / "schema.preview.json").read_text("utf-8"))
        self.policy["rules"].pop()
        self.assertTrue(invoke(args(), 2)["preview_allowed"])
        for broken in (["--" + ERROR], ["--source-id", MARK], args() + ["--output", ERROR],
                       args() + ["--path", ERROR], args() + [MARK]):
            self.assertFalse(invoke(broken, 2)["preview_allowed"])
        progress = []
        self.run_plan(options=dict(self.configure(), progress=progress.append))
        with patch.object(planner, "inventory", side_effect=RuntimeError(MARK + ERROR)):
            self.assertFalse(invoke(args(), 2)["preview_allowed"])
            self.run_plan(options=dict(self.configure(), progress=progress.append), preview=False)
        self.assertEqual(progress, ["checking_structure", "checking_rules", "checking_structure"])
        self.assert_clean(*progress)

    def test_registry_duplicates_and_policy_path(self):
        options = self.configure()
        dup = json.dumps(self.sources)[:-1] + "," + json.dumps(self.sources)[1:]
        with patch.dict(os.environ, HARNESS77_DATA_SOURCES=dup), patch.object(planner, "inventory") as scan:
            self.assertEqual(planner.build_plan(**dict(options, sources=None))["exit_code"], 2)
            scan.assert_not_called()
        outside = self.home / "empty.json"
        outside.write_text("{}", "utf-8")
        self.assertIn("policy_keys", self.run_plan(options=dict(options, policy=outside))["conflicts"])
        self.assertEqual(self.plan["unclassified_fields"], len(self.inv["fields"]))
        for group in self.plan["decisions"].values():
            self.assertTrue(all(d["op"] == "block" for d in group.values()))
