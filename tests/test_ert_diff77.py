"""Compare revisions built from the same ERT template."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import artifacts, cli, form77
from harness77.ert_module import encode_dialog, parse_dialog
from test_ert_dialog import DIALOG, make_ert


PRINT_DIALOG = DIALOG.replace("&Набор Э0.2", "Печать").replace("ВыгрузкаЭ02()", "ПечатьСтарая()")
PRINT_MODULE = ("Процедура ПечатьСтарая()\r\nКонецПроцедуры\r\n"
                "Процедура ПечатьНовая()\r\nКонецПроцедуры\r\n")


class ErtDiffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="h77-ert-diff-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.before = self.ert("до.ert", PRINT_DIALOG, PRINT_MODULE)

    def ert(self, name, dialog, module):
        path = self.root / name
        path.write_bytes(make_ert(encode_dialog(dialog), module))
        return path

    def command(self, before, after, output_format="json"):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = cli.main(["ert-diff", str(before), str(after), "--format", output_format])
        output, error = stdout.getvalue(), stderr.getvalue()
        if code == 2:
            self.assertEqual(output, "")
            return code, json.loads(error)
        self.assertEqual(error, "")
        return code, json.loads(output) if output_format == "json" else output

    def test_formula_change_and_rebuild_without_edits(self):
        source, layout = self.root / "module.1s", self.root / "form.json"
        artifacts.extract(self.before, source)
        form77.extract(self.before, layout)
        rebuild = self.root / "пересборка.ert"
        artifacts.build(self.before, source, rebuild, form=layout)

        description = json.loads(layout.read_bytes())
        description["controls"][1]["formula"] = "ПечатьНовая()"
        layout.write_text(form77.dumps(description), encoding="utf-8")
        changed = self.root / "после.ert"
        artifacts.build(self.before, source, changed, form=layout)
        inputs = {path: path.read_bytes() for path in (self.before, changed, rebuild)}

        code, report = self.command(self.before, changed)
        self.assertEqual((code, report["status"]), (1, "failed"))
        self.assertEqual(report["module"], {"routines": [], "diff": []})
        self.assertEqual(report["form"], [])
        self.assertEqual(report["controls"], [
            {"id": 4153, "caption": "Печать", "property": "formula",
             "before": "ПечатьСтарая()", "after": "ПечатьНовая()"},
        ])
        self.assertEqual(self.command(self.before, changed, "text"),
                         (1, 'Элемент 4153 "Печать" / formula: "ПечатьСтарая()" → "ПечатьНовая()"\n'))
        code, report = self.command(self.before, rebuild)
        self.assertEqual((code, report["status"], report["module"], report["form"], report["controls"]),
                         (0, "passed", {"routines": [], "diff": []}, [], []))
        self.assertEqual(self.command(self.before, rebuild, "text"), (0, ""))
        self.assertEqual({path: path.read_bytes() for path in inputs}, inputs)

    def test_routine_changes_and_complete_module_diff(self):
        old = ('Перем Итог;\n// Функция Обман()\n'
               'Процедура Чтение(А) Далее;\n'
               'Процедура Чтение(А) Сообщить("КонецПроцедуры"); КонецПроцедуры\n'
               'Procedure Removed() EndProcedure\n'
               'Procedure Same() EndProcedure\nИтог = 1;\n')
        new = old.replace('Чтение(А) Сообщить', 'чтение(А) // вызов\nСообщить').replace(
            'Procedure Removed() EndProcedure\n',
            'Function Added() Return 1; EndFunction Procedure Next() EndProcedure\n').replace('Итог = 1;', 'Итог = 2;')
        before = self.ert("старый-модуль.ert", PRINT_DIALOG, old)
        after = self.ert("новый-модуль.ert", PRINT_DIALOG, new)
        code, report = self.command(before, after)

        self.assertEqual(code, 1)
        routines = report["module"]["routines"]
        names = [tuple(row[side]["name"] if row[side] else None for side in ("before", "after"))
                 for row in routines]
        self.assertEqual(names,
                         [("Чтение", "чтение"), (None, "Added"), (None, "Next"), ("Removed", None)])
        self.assertEqual((routines[0]["before"]["line"], routines[0]["after"]["line"]), (4, 4))
        self.assertEqual(routines[1]["after"]["kind"], "function")
        self.assertIn("-Итог = 1;", report["module"]["diff"])
        self.assertIn("+Итог = 2;", report["module"]["diff"])
        self.assertEqual((report["form"], report["controls"]), ([], []))

    def test_control_removal_order_and_property_changes(self):
        tree = parse_dialog(PRINT_DIALOG)
        section = next(section for section in tree if section[:1] == ["Controls"])
        close, button, _ = section[1:]
        close[0] = "Выход"
        section[1:] = [button, close]
        after = self.ert("другие-элементы.ert", form77.serialize_dialog(tree), PRINT_MODULE)
        code, report = self.command(self.before, after)
        self.assertEqual(code, 1)
        self.assertEqual(report["form"], [{"property": "control_order", "before": [4152, 4153],
                                           "after": [4153, 4152]}])
        renamed, removed = report["controls"]
        self.assertEqual(renamed, {"id": 4152, "caption": "Выход", "property": "caption",
                                   "before": "Закрыть", "after": "Выход"})
        self.assertEqual((removed["id"], removed["before"]["identifier"], removed["after"]),
                         (4154, "выбДатаНач", None))
        _, reverse = self.command(after, self.before)
        self.assertEqual(reverse["controls"][1]["after"], removed["before"])
        self.assertIsNone(reverse["controls"][1]["before"])

    def test_refuses_broken_or_ambiguous_ert(self):
        broken = self.root / "повреждённая.ert"
        broken.write_bytes(b"broken")
        ambiguous = self.ert("повторный-id.ert", PRINT_DIALOG.replace('"4154"', '"4153"'), PRINT_MODULE)
        for path, message in ((broken, "OLE/CFB"), (ambiguous, "Повторный ID")):
            with self.subTest(path=path.name):
                code, error = self.command(self.before, path)
                self.assertEqual((code, error["status"]), (2, "blocked"))
                self.assertIn(path.name, error["error"])
                self.assertIn(message, error["error"])


if __name__ == "__main__":
    unittest.main()
