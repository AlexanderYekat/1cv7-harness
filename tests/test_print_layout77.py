import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest

from harness77 import print_forms77
from harness77.moxcel77 import form_table
from harness77.worksheet77 import Sheet
from test_md77 import md_bytes, streams_of


EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "print-layout"


class PrintLayoutTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = print_forms77.main(list(map(str, args)))
        self.assertEqual(result, code, err.getvalue())
        return json.loads(out.getvalue()) if out.getvalue() else err.getvalue()

    def spec(self, data):
        path = self.root / "spec.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_create_read_edit_then_check_real_output_contract(self):
        source, edited, result = [self.root / name for name in ("source.mxl", "edited.mxl", "result.mxl")]
        self.cli("create", "--spec", EXAMPLE / "layout.json", "--output", source)
        initial = self.cli("read", source)
        self.assertEqual(initial["cells"]["R2C2"]["kind"], "expression")
        self.assertEqual(initial["sections"]["rows"], {"Шапка": [1, 1], "Строка": [2, 2]})
        self.cli("edit", source, "--spec", EXAMPLE / "changes.json", "--output", edited)
        after = self.cli("read", edited)
        self.assertEqual(after["page"], initial["page"])
        self.assertEqual(after["cells"]["R1C1"]["style"], initial["cells"]["R1C1"]["style"])
        mismatch = self.cli("check", edited, "--expect", EXAMPLE / "expected.json", code=1)
        self.assertEqual(mismatch["differences"][0]["reason"], "unresolved_expression")
        self.cli("edit", edited, "--spec", self.spec({"cells": {"R2C2": {"text": "Отдел 42", "kind": "text"}}}),
                 "--output", result)
        self.assertTrue(self.cli("check", result, "--expect", EXAMPLE / "expected.json")["passed"])
        bad = self.cli("check", result, "--expect", self.spec({"cells": {"R2C2": "42", "R3C1": ""}}), code=1)
        self.assertEqual([x["cell"] for x in bad["differences"]], ["R2C2", "R3C1"])

    def test_nested_md_multiple_sheets_and_new_sheet_preserve_other_streams(self):
        folder = "Document/Document_Number238/WorkBook"
        desc = b'{"Container.Contents",{"Moxcel.Worksheet","Page.A","Original",""}}'
        raw = Sheet.empty().encode()
        original = md_bytes(extra={folder+"/Container.Contents": desc, folder+"/Page.A": raw})
        src, built, edited = [self.root / name for name in ("original.md", "new.md", "changed.md")]
        src.write_bytes(original)
        self.cli("create", "--container", src, "--workbook", folder, "--new-sheet", 'Мой "акт"',
                 "--spec", EXAMPLE / "layout.json", "--output", built)
        self.assertEqual(self.cli("sheets", built), [
            {"path": folder+"/Page.A", "title": "Original"}, {"path": folder+"/Page.1", "title": 'Мой "акт"'}])
        contents = streams_of(built.read_bytes())[folder + "/Container.Contents"]
        self.assertEqual(form_table(contents, '{"MoxelName","Мой ""акт""",""}'.encode("cp1251")), "Page.1")
        self.cli("read", built, code=2)
        self.cli("edit", built, "--sheet", folder+"/Page.1", "--spec", EXAMPLE / "changes.json", "--output", edited)
        old, new = streams_of(original), streams_of(edited.read_bytes())
        self.assertEqual({k: v for k, v in old.items() if not k.endswith("Container.Contents")},
                         {k: new[k] for k in old if not k.endswith("Container.Contents")})
        self.assertEqual(src.read_bytes(), original)
        self.assertEqual(self.cli("read", edited, "--sheet", folder+"/Page.1")["cells"]["R1C1"]["text"], "Акт передачи")

    def test_long_text_sparse_coordinates_bounds_and_failures_before_publication(self):
        src = self.root / "layout.mxl"
        data = {"cells": {"R2C3": {"text": "Я"*65534}}, "row_heights": {"2": 90}, "column_widths": {"3": 120},
                "areas": {"Сумма": ["R2C3", "R2C3"]}, "merged_ranges": [["R1C1", "R1C2"]]}
        self.cli("create", "--spec", self.spec(data), "--output", src)
        initial = src.read_bytes()
        desc = self.cli("read", src)
        for k in ("merged_ranges", "column_widths", "row_heights"):
            self.assertEqual(desc[k], data[k])
        self.assertEqual(desc["areas"]["Сумма"]["range"], data["areas"]["Сумма"])
        self.assertEqual(desc["cells"]["R2C3"]["text"], "Я"*65534)
        self.cli("edit", src, "--spec", self.spec({}), "--output", src, code=2)
        for bad in ({"cells": {"R1C0": {}}}, {"cells": {"R1C1": {"style": {"bold": 2}}}},
                    {"sections": {"rows": {"bad": [1, 99]}}}, {"areas": {"X": ["R2C2", "R1C1"]}}):
            output = self.root / "bad.mxl"
            self.cli("edit", src, "--output", output, "--spec", self.spec(bad), code=2)
            self.assertFalse(output.exists())
        self.assertEqual(src.read_bytes(), initial)
        for blob in (initial[:-1], initial + b"tail", initial[:54], initial[:11] + bytes([8]) + initial[12:]):
            with self.assertRaises(ValueError):
                Sheet.read(blob)

    def test_page_setup_and_invalid_expected_cells(self):
        self.assertEqual(self.cli("page-setup", "--spec", self.spec({"orientation": 2, "left": 10}))["source"],
                         "Таб.ПараметрыСтраницы(2,,,10,,,,,,,,);")
        self.cli("page-setup", "--spec", self.spec({"orientation": True}), code=2)
        self.cli("page-setup", "--spec", self.spec({"left": -10}), code=2)

    def test_compare_independent_native_mxl_and_report_mismatched_appearance(self):
        formed = EXAMPLE / "formed.mxl"
        self.assertEqual(self.cli("check", formed, "--expect", EXAMPLE / "expected.json"),
                         {"passed": True, "checked": 3, "differences": []})
        expected = {"cells": {"R2C2": {"style": {"italic": False}}}}
        result = self.cli("check", formed, "--expect", self.spec(expected), code=1)
        self.assertEqual(result["differences"], [{"cell": "R2C2", "field": "italic", "actual": True, "expected": False}])
        self.cli("check", formed, "--expect", self.spec({"cells": {"R1C2": {"style": {"bold": None}}}}), code=2)
