"""Portable checks of an external DBF upgrade. No 1C or client base required."""
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

from harness77 import basecopy77 as copies, tis77 as tis
from harness77 import tis_offline77 as offline
from harness77.report77 import sha256_file
from test_schema77 import fixture


def dbf(path, fields, rows):
    header = bytearray(32)
    header[0] = 3
    width = 1 + sum(n for _, n in fields)
    struct.pack_into("<IHH", header, 4, len(rows), 33 + len(fields) * 32, width)
    for name, size in fields:
        field = bytearray(32)
        field[:len(name)] = name.encode("ascii")
        field[11], field[16] = ord("C"), size
        header.extend(field)
    path.write_bytes(header + b"\r" + b"".join(row.ljust(width) for row in rows) + b"\x1a")


class CopyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.base = root / "base"
        self.base.mkdir()
        self.dest = root / "copy"
        exe = root / "1cv7l.exe"
        exe.write_bytes(b"platform stub")
        md, dd = self.base / "1Cv7.MD", self.base / "1Cv7.DD"
        md.write_bytes(fixture())
        tables = ["1SUSERS", "1SJOURN", "SC133", "DH238", "DT238"]
        dd.write_text("D=DDV7120|\n" + "".join("T=" + name + " |\n" for name in tables)
                      + "F=SP241 |МаркаBase64 |C |191 |0 \n", "cp1251")
        for name in tables:
            fields = [("SP241", 191)] if name == "DT238" else [("ID", 9)]
            dbf(self.base / (name + ".DBF"), fields, [b" abc", b" xyz", b" abc"])
        (self.base / "cash.dll").write_bytes(b"driver")
        self.driver = Mock()
        self.driver.registered.return_value = True
        self.opts = dict(base=self.base, exe=exe, md_sha256=sha256_file(md), dd_sha256=sha256_file(dd),
                         copy_path=self.dest, driver=self.driver)
        self.candidate = root / "transport.MD"
        self.candidate.write_bytes(b"damaged")
        for mock in (patch.object(tis, "pe_machine", return_value=0x14C),
                     patch.object(tis, "EXE_SHA", sha256_file(exe))):
            mock.start()
            self.addCleanup(mock.stop)

    def upgrade(self, **options):
        return tis.execute(**(self.opts | dict(candidate=self.candidate, modules=self.base.parent,
                                               user="Tester") | options))

    def test_files_and_closed_source(self):
        checked = tis.execute(**self.opts)
        self.assertEqual(checked["status"], "passed", checked)
        self.assertFalse(checked["platform_checked"])
        self.assertNotIn("cash.dll", tis._inventory(self.base))
        with patch.object(copies, "open_in_1c", return_value="1SJOURN.DBF"):
            self.assertIn("занята", self.upgrade()["reason"])
        self.assertIn("SHA-256", self.upgrade(dd_sha256="0" * 64)["reason"])
        self.assertIn("совпадать", self.upgrade(copy_path=self.base)["reason"])
        self.assertFalse(self.dest.exists())
        self.driver.configure.assert_not_called()

    def test_previous_run_is_untouched(self):
        self.dest.mkdir()
        marker = self.dest / copies.MARKER
        marker.write_text('{"run_id":"previous","complete":false}', "utf-8")
        result = self.upgrade()
        self.assertEqual((result["status"], result["stage"]), ("blocked", "copy_path"))
        self.assertTrue(marker.is_file())
        self.driver.configure.assert_not_called()

    def test_unknown_table_and_mismatched_dd(self):
        unknown = self.base / "EXTRA.DBF"
        dbf(unknown, [("ID", 9)], [b" "])
        self.assertIn("незнакомый", self.upgrade()["reason"])
        unknown.unlink()
        dd = self.base / "1Cv7.DD"
        dd.write_bytes(dd.read_bytes().replace(b"|191 ", b"|190 "))
        self.assertIn("МаркаBase64", self.upgrade(dd_sha256=sha256_file(dd))["reason"])
        self.driver.configure.assert_not_called()

    def test_partial_file_plans_are_rejected_before_copy(self):
        full = {"requires_reorganization": True, "enumeration": {"id": 500},
                "attribute": {"catalog": "Номенклатура", "type_source": "enumeration"},
                "browser": {"document": "ЧекККМ", "preserve": "МаркаBase64"}}
        for omit in ("enumeration", "attribute", "browser", None):
            plan = {key: value for key, value in full.items() if key != omit}
            if not omit:
                plan["attribute"] = dict(full["attribute"], type_source="template")
            draft = {"plan": plan, "output": {"sha256": sha256_file(self.candidate)}}
            with self.subTest(omit=omit), patch.object(tis.md77, "build", return_value=draft):
                report = self.upgrade()
                self.assertEqual((report["status"], report["stage"]), ("blocked", "plan"))
                self.assertIn("полный проект", report["reason"])
                self.assertFalse(self.dest.exists())
                self.driver.configure.assert_not_called()

    def test_rejected_md_never_loaded(self):
        draft = {"plan": {"requires_reorganization": True, "enumeration": {"id": 500},
                          "attribute": {"catalog": "Номенклатура", "type_source": "enumeration"},
                          "browser": {"document": "ЧекККМ", "preserve": "МаркаBase64"}},
                 "output": {"sha256": "f" * 64}}
        with patch.object(tis.md77, "build", return_value=draft):
            result = self.upgrade()
        self.assertEqual((result["status"], result["stage"]), ("blocked", "plan"))
        self.assertIn("не совпадает", result["reason"])
        self.assertFalse(self.dest.exists())
        self.driver.configure.assert_not_called()

    def test_exercise_requires_reviewed_configuration(self):
        self.candidate.write_bytes(fixture())
        draft = {"plan": {}, "output": {"sha256": sha256_file(self.candidate)}}
        with patch.object(tis, "_project", return_value=draft):
            result = self.upgrade(accept_reorganization=True, exercise=True)
        self.assertEqual((result["status"], result["stage"]), ("blocked", "plan"))
        self.assertIn("автономного сценария", result["reason"])
        self.assertTrue(result["source_unchanged"])
        self.driver.configure.assert_not_called()
        self.driver.exercise.assert_not_called()

    def test_original_bodies_are_retained_after_offline_exit(self):
        header = "Процедура Открыть() Далее\nПроцедура Открыть()\n    Перем Номер;\n"
        body = "    Печать();\nКонецПроцедуры\n"
        protected = offline.before_body(header + body, "Открыть", "    Проверка();")
        self.assertEqual(protected, header + "    Проверка();\n    Возврат;\n" + body)
        with self.assertRaisesRegex(ValueError, "неоднозначный"):
            offline.before_body((header + body) * 2, "Открыть", "")

    def test_decline_and_incomplete_load(self):
        def refuse(exe, dest, user, candidate, report, accept):
            self.assertFalse(accept)
            self.assertNotEqual(self.base, dest)
            self.assertFalse((dest / "cash.dll").exists())
            report.update(platform_checked=True, loaded=True, stage="reorganization")
            raise ValueError("Отмена")

        draft = {"plan": {}, "output": {"sha256": sha256_file(self.candidate)}}
        with patch.object(tis, "_project", return_value=draft):
            self.driver.configure.side_effect = refuse
            report = self.upgrade()
            self.assertEqual(report["stage"], "reorganization")
            self.assertIn("Отмена", report["reason"])
            self.assertTrue(report["loaded"])
            self.assertFalse(report["reorganized"])
            self.assertTrue(report["source_unchanged"] and report["cleanup"]["removed"])
            self.assertFalse(self.dest.exists())
            self.driver.configure.side_effect = None
            result = self.upgrade(accept_reorganization=True)
            self.assertEqual((result["status"], result["stage"]), ("blocked", "load"))
            self.driver.exercise.assert_not_called()
            self.assertTrue(result["cleanup"]["removed"])

    def test_corrupt_table_and_record_comparison(self):
        path = self.base / "SC133.DBF"
        before = tis.snapshot(path)
        fields = [("ID", 9), ("SP507", 9)]
        dbf(path, fields, [b" abc", b" abc", b" xyz"])
        self.assertEqual(before, tis.snapshot(path, additional="SP507"))
        dbf(path, fields, [b" abc", b" xyz", b" xyz"])
        self.assertNotEqual(before, tis.snapshot(path, additional="SP507"))
        dbf(path, fields, [b" abc      x"])
        with self.assertRaisesRegex(ValueError, "заполнена"):
            tis.snapshot(path, additional="SP507")
        path.write_bytes(path.read_bytes()[:-3])
        self.assertEqual(self.upgrade()["stage"], "files")

    def test_mutation_during_copy_detected(self):
        inventory = tis._inventory(self.base)
        (self.base / "1Cv7.DD").write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "не совпал"):
            tis._fresh(self.base, self.dest, inventory, "rid")
        self.assertFalse(copies.remove(self.dest, run_id="someone-else")["removed"])
        self.assertTrue(copies.remove(self.dest, run_id="rid")["removed"])
