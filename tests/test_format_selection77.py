import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from harness77 import cli
from harness77.format_selection77 import format_selection


SAMPLES = Path(__file__).resolve().parents[1] / "docs/directions/formatting"


class FormatSelectionTests(unittest.TestCase):
    def test_golden_and_second_pass(self):
        before, after = [(SAMPLES / name).read_bytes() for name in ("before.1s", "after.1s")]
        self.assertEqual(format_selection(before, 2, 2)[0], after)
        for enc in ("utf-8", "utf-8-sig", "cp1251"):
            for newline in ("\n", "\r\n"):
                with self.subTest(encoding=enc, newline=newline):
                    source, expected = [b.decode().replace("\r\n", "\n").replace("\n", newline).encode(enc)
                                        for b in (before, after)]
                    result, info = format_selection(source, 2, 3, routine_suffix="77")
                    self.assertEqual(result, expected)
                    self.assertEqual(info, {"encoding": enc, "changes": [{"line": 2, "column": 6}],
                                            "violations": []})
                    again, info = format_selection(result, 2, 3)
                    self.assertEqual((again, info["changes"]), (result, []))
                    self.assertEqual(format_selection(source, 3, 3)[0], source)

    def test_names_are_checked_without_renaming(self):
        text = ('Функция Имя77()\r\n  Т="Имя\n  |Имя=2"; // Имя\r\n  Возврат Т;\nКонецФункции\n'
                'Процедура Имя()\nКонецПроцедуры')
        output, report = format_selection(text.encode(), 2, 3, routine_suffix="77")
        self.assertEqual(output.decode(), text.replace("Т=", "Т = "))
        self.assertEqual(report["violations"], [{"name": "Имя", "line": 6, "column": 11,
                                                 "expected_suffix": "77"}])

    def test_comparisons_strings_parameters_and_comments(self):
        source = ('Процедура П77(Знач К=1)\nЕсли К=2 Тогда А\t =\t"Б=""нет"""; Б=3; // В=4\n'
                  'КонецЕсли;\nКонецПроцедуры\n')
        expected = source.replace("А\t =\t", "А = ").replace("Б=3", "Б = 3")
        self.assertEqual(format_selection(source.encode(), 1, 4)[0], expected.encode())

    def test_malformed_or_unsupported_input(self):
        for source, start, end in ((b'X="abc', 1, 1), (b"X=3;", 1, 2), (b"X=3;", 0, 1),
                                   (b"X=3;\x00", 1, 1), ("X=3;".encode("utf-16"), 1, 1)):
            with self.subTest(source=source), self.assertRaises(ValueError):
                format_selection(source, start, end)

    def test_cli_only_creates_new_output_and_reports_name_violation(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            source = Path(folder) / "original.1s"
            output = Path(folder) / "output.1s"
            source.write_bytes((SAMPLES / "before.1s").read_bytes())
            args = ["format-selection", str(source), "--lines", "2:3"]
            self.assertEqual(cli.main(args), 0)
            self.assertFalse(output.exists())
            self.assertEqual(cli.main(args + ["--routine-suffix", "99"]), 1)
            self.assertEqual(cli.main(args + ["--output", str(output)]), 0)
            self.assertEqual(output.read_bytes(), (SAMPLES / "after.1s").read_bytes())
            self.assertEqual(cli.main(args + ["--output", str(source)]), 2)
            self.assertEqual(source.read_bytes(), (SAMPLES / "before.1s").read_bytes())
