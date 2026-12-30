"""Expression and statement regressions for 1C 7.7."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77 import ert_module, lint77

from stage4_fixtures import base_scenario, write_project, write_sim_stand


# K3, K4 and K6 in docs/tasks/009-protocol-root-cascade-acceptance.md.
BROKEN = """Процедура Проба77()
    А77 = ;
    А77 = 1 // потерян разделитель
    Б77 = 2;
КонецПроцедуры

Функция Проверка77()
    А77 = 1;
    Возврат А77 + ;
КонецФункции
"""
EXPECTED = [('L7718', 2, 9), ('L7719', 3, 12), ('L7718', 9, 17)]
FIXED = (BROKEN.replace('А77 = ;', 'А77 = 1;')
         .replace('1 //', '1; //').replace('А77 + ;', 'А77 + 2;'))
RETURN_CASES = json.loads((Path(__file__).parent / "fixtures/lint77/return_comparison.json").read_text("utf-8"))


def comparison(body):
    return f'Функция Сравнить77(А, Б)\n    {body}\nКонецФункции\n'


class StatementTests(unittest.TestCase):
    def findings(self, text):
        source = lint77.Source('module.1s', '', text)
        return [(d['rule'], d['line'], d['column']) for d in lint77.analyze([source])['diagnostics']
                if d['rule'] in {'L7718', 'L7719'}]

    def test_native_defects_and_recovery(self):
        self.assertEqual(self.findings(BROKEN), EXPECTED)
        self.assertEqual(self.findings(FIXED), [])

    def test_native_return_matrix_in_source_and_ert(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_project(root)
            for case in RETURN_CASES:
                body = case["body"]
                with self.subTest(body=body):
                    text = comparison(body)
                    source = root / "module.1s"
                    source.write_text(text, "utf-8")
                    output = root / (case["name"] + ".ert")
                    ert_module.replace_text(root / "form.ert", source, output)
                    expected = [] if case["compiles"] else [("L7726", "error", 2,
                                5 + next(i for i, ch in enumerate(body) if ch in "=<>"))]
                    for path in (source, output):
                        findings = lint77.analyze(lint77.load_sources(path))["diagnostics"]
                        self.assertEqual([(d["rule"], d["severity"], d["line"], d["column"])
                                          for d in findings], expected)

    def test_return_skips_only_ternary_conditions_and_recovers(self):
        for value in ('?(А = Б, 1, 0)', 'Строка(?((А <> Б), "=", ">"))',
                      '?(Мин(А, Б) = 0, ?(Б <= А, 1, 2), 3)', 'А + Б // = Б',
                      'А.Поле', '"а = б"', 'А[Б]'):
            with self.subTest(value=value):
                item = lint77.parse(lint77.Source("", "", comparison("Возврат " + value + ";")))
                self.assertFalse(item.diagnostics)
        for value in ('?(А = Б, А > Б, 0)', '?(А = Б, 1, А > Б)', '?(А = Б, 1, 0) > 0',
                      'А.РазмерСписка() > Б.РазмерСписка()'):
            text = comparison("Возврат " + value + ";")
            item = lint77.parse(lint77.Source("", "", text))
            self.assertEqual([(d.rule, d.column) for d in item.diagnostics],
                             [("L7726", text.splitlines()[1].index(">") + 1)])
        text = ('Function Compare(A, B)\n    ReTuRn A // = ignored\n        <= B\nEndFunction\n'
                'Procedure Next77()\n    X = ;\nEndProcedure')
        parsed = lint77.parse(lint77.Source("", "", text))
        self.assertIn("next77", parsed.symbols)
        self.assertEqual([(d.rule, d.line, d.column) for d in parsed.diagnostics],
                         [("L7726", 3, 9), ("L7718", 6, 7)])

    def test_empty_rhs_and_trailing_operators(self):
        self.assertEqual(self.findings('X =\n'), [('L7718', 1, 3)])
        self.assertEqual(self.findings('X = (1 + );\nF(2 * , 3);\nReturn A And'), [
            ('L7718', 1, 8), ('L7718', 2, 5), ('L7718', 3, 10)])
        self.assertEqual(self.findings('If X Then\n A =\nElse\n A = 1\nEndIf;'), [('L7718', 2, 4)])

    def test_missing_separator_with_calls_and_indexed_targets(self):
        self.assertEqual(self.findings('А[1] = Объект.Метод() Сообщить(А[1])\nОбъект.Поле = 2;'), [
            ('L7719', 1, 22), ('L7719', 1, 37)])
        self.assertEqual(self.findings('X = 1\nReturn;'), [('L7719', 1, 6)])
        self.assertEqual(self.findings('А = "а\n|б"\nБ = 2;'), [('L7719', 2, 4)])

    def test_legal_continuations_and_delimiters(self):
        text = ('Функция Пример()\n'
                '    А = 1 + // Б = 2;\n'
                '        -1;\n'
                '    Б = А\n        = 0;\n'
                '    В = Объект\n        .Метод(, (1 + 2), ";")\n        + 1;\n'
                '    Г = "строка ;\n| Не = 1";\n'
                '    Если А = 1 Тогда\n        А = 2\n'
                '    ИначеЕсли Первый.Вид() <> Второй.Вид() Тогда\n'
                '        А = Объект.И\n'
                '    Иначе\n        Возврат\n'
                '    КонецЕсли;\n'
                '    Возврат А\n'
                'КонецФункции')
        self.assertEqual(self.findings(text.replace('\n', '\r\n')), [])

    def test_cli_and_run_static_use_the_same_rules(self):
        def cli(*args):
            return subprocess.run([sys.executable, '-B', '-m', 'harness77', *map(str, args)],
                                  capture_output=True, encoding='utf-8', timeout=30)

        with tempfile.TemporaryDirectory(prefix='harness77-statements-') as temp:
            root = Path(temp)
            stand = write_sim_stand(root, base_scenario())
            for source_text, expected_exit, expected in (
                    (BROKEN, 1, EXPECTED), (FIXED, 0, []),
                    (comparison("Возврат А = Б;"), 1, [("L7726", 2, 15)]),
                    (comparison("Return (А = Б);"), 1, [("L7726", 2, 15)]),
                    (comparison("Если А = Б Тогда Возврат 1; КонецЕсли; Возврат 0;"), 0, [])):
                with self.subTest(expected_exit=expected_exit):
                    project = write_project(root, source_text=source_text)
                    source = root / 'module.1s'
                    original = source_text.replace('\n', '\r\n').encode('cp1251')
                    source.write_bytes(original)
                    lint = cli('lint', source, '--dialog', root / 'form.ert', '--format', 'json')
                    self.assertEqual(lint.returncode, expected_exit, lint.stderr)
                    report = json.loads(lint.stdout)
                    self.assertEqual([(d['rule'], d['line'], d['column']) for d in report['diagnostics']],
                                     expected)
                    self.assertEqual((report['errors'], report['warnings']), (len(expected), 0))

                    run = cli('run', '--project', project, '--stand', stand, '--output-root', root / 'runs')
                    self.assertEqual(run.returncode, expected_exit, run.stderr or run.stdout)
                    run_dir = Path(json.loads(run.stdout)['run_dir'])
                    result = json.loads((run_dir / 'run.json').read_text(encoding='utf-8'))
                    static = next(stage for stage in result['stages'] if stage['stage'] == 'static')
                    self.assertEqual(static['diagnostics'], report['diagnostics'])
                    self.assertEqual(source.read_bytes(), original)
