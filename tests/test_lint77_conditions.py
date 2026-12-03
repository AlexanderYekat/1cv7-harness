import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77 import lint77

from stage4_fixtures import base_scenario, write_project, write_sim_stand


CONDITION_RULES = {'L7715', 'L7716', 'L7717'}


def findings(text):
    source = lint77.Source('test.1s', '', text)
    return [(d['rule'], d['line'], d['column']) for d in lint77.analyze([source])['diagnostics']
            if d['rule'] in CONDITION_RULES]


class ConditionalTests(unittest.TestCase):
    def test_missing_delimiter_in_each_header(self):
        text = "Если 1\nИначеЕсли 2\nИначеЕсли 3 Тогда\nКонецЕсли;"
        self.assertEqual(findings(text), [("L7715", 1, 1), ("L7715", 2, 1)])

    def test_nested_condition_cannot_lend_then_to_outer_one(self):
        text = "If 1\n  If 2 Then\n  EndIf;\nEndIf;"
        self.assertEqual(findings(text), [("L7715", 1, 1)])

    def test_empty_condition_and_stray_then(self):
        self.assertEqual(findings("Если () Тогда\nКонецЕсли;\nThen"), [("L7715", 1, 9), ("L7715", 3, 1)])
        self.assertEqual(findings("If 1 Then\nElsIf // comment\n Then\nEndIf"), [("L7715", 3, 2)])

    def test_empty_while_points_at_do_and_recovers(self):
        text = "While // ignored\r\n () do\r\nEndDo;\r\nПока Цикл\r\nКонецЦикла;"
        self.assertEqual(findings(text), [('L7715', 2, 5), ('L7715', 4, 6)])
        self.assertEqual(findings("Пока 0 Цикл\nКонецЦикла;"), [])

    def test_statement_end_and_eof(self):
        self.assertEqual(findings("If 1; Then\nEndIf;\n  Если 1"), [
            ("L7715", 1, 1), ("L7715", 1, 7), ("L7715", 3, 3)])

    def test_valid_multiline_condition(self):
        text = ('Если ((Флаг <> 0) И\r\n  // Тогда, Иначе, КонецЕсли\r\n  (Объект.Тогда() = 1))\r\n'
                ' Тогда\r\nИначеЕсли Не (Флаг = 0) Тогда\r\nИначе\r\nКонецЕсли;')
        self.assertEqual(findings(text), [])

    def test_keywords_in_literals_comments_and_members(self):
        text = ('Сообщить("Если ""Иначе""\n|Then"); // Тогда\n'
                "А = '01.01.2000'; Объект.Если(); Объект.Then();")
        self.assertEqual(findings(text), [])
        self.assertEqual(findings('If X.тогда("Then") // Then\nEndIf;'), [("L7715", 1, 1)])

    def test_branch_order_belongs_to_innermost_block(self):
        valid = "IF a THEN ELSE IF b Then eLsIF c tHeN else endif; ENDIF;"
        self.assertEqual(findings(valid), [])
        text = "Если 1 Тогда\nИначе\n  Если 2 Тогда\n  Иначе\n  КонецЕсли;\nИначеЕсли 3 Тогда\nИначе\nКонецЕсли;"
        self.assertEqual(findings(text), [("L7716", 6, 1), ("L7716", 7, 1)])

    def test_container_location_survives_linting(self):
        source = lint77.Source('base.md', 'Document_Number2/MD Programm text', 'If Flag\nEndIf')
        issue, = lint77.analyze([source])['diagnostics']
        self.assertEqual((issue['path'], issue['module']), (source.path, source.module))
        self.assertEqual((issue['severity'], issue['rule']), ('error', 'L7715'))

    def test_two_comparisons_are_enough_and_outer_parentheses_do_not_fix_them(self):
        for condition in ("А77 = 1 ИЛИ А77 = 2", "(А77 = 1 ИЛИ А77 = 2)"):
            with self.subTest(condition=condition):
                line = f"Если {condition} Тогда"
                self.assertEqual(findings(line + "\nКонецЕсли;"),
                                 [("L7717", 1, i + 1) for i, c in enumerate(line) if c == "="])
        for condition in ("А77 = 1", "(А77 = 1) ИЛИ (А77 = 2)",
                          "((А77 = 1) ИЛИ (А77 = 2)) И (Б77 > 0)"):
            self.assertEqual(findings(f"Если {condition} Тогда\nКонецЕсли;"), [])

    def test_one_finding_per_ungrouped_comparison_in_multiline_elsif(self):
        text = ("Если А = 0 Тогда\r\nИначеЕсли (А > 0) И\r\n"
                "   Б <= 2 // И В = 9\r\n   ИЛИ В <> 3 Тогда\r\nКонецЕсли;")
        self.assertEqual(findings(text), [("L7717", 3, 6), ("L7717", 4, 10)])

    def test_while_and_english_keywords(self):
        line = "wHiLe (A + 1) >= 3 aNd NOT (B < 2) Or C = 0 Do"
        self.assertEqual(findings(line + "\nEndDo;"),
                         [("L7717", 1, line.index(">=") + 1), ("L7717", 1, line.index("= 0") + 1)])
        self.assertEqual(findings("Пока (А >= 0) И (Б <> 2) Цикл\nКонецЦикла;"), [])

    def test_calls_indexes_and_arguments_have_separate_expression_scopes(self):
        text = ('Если (Массив[Индекс] = Выбрать(1, 2)) И '
                '(Объект.И("ИЛИ А = Б") <> "И") Тогда\nКонецЕсли;')
        self.assertEqual(findings(text), [])
        nested = 'If F(?(A=1 Or B=2, 1, 2), X[3]) > 0 Then\nEndIf;'
        self.assertEqual(findings(nested), [("L7717", 1, nested.index("=1") + 1),
                                             ("L7717", 1, nested.index("=2") + 1)])
        # An operator in one argument cannot combine comparisons in another.
        self.assertEqual(findings("If F(A=1, B And C) > 0 Then\nEndIf;"), [('L7717', 1, 11), ('L7717', 1, 17)])
        self.assertEqual(findings("If F(A=1, (B=0) And (C=1)) > 0 Then\nEndIf;"), [])

    def test_unary_not_and_non_condition_text_do_not_trigger_the_rule(self):
        self.assertEqual(findings('Если НЕ (А = 1) Тогда\nСообщить("Если А=1 И Б=2 Тогда");'
                                  '\n// Если А=1 И Б=2 Тогда\nКонецЕсли;'), [])
        self.assertEqual(findings("Если (А = 1 И Б = 2] Тогда\nКонецЕсли;"), [])

    def test_positions_for_negation_and_mixed_flag_operands(self):
        for condition, marks in [('Not A <= 1', ['<=']), ('Flag And A = 1', ['Flag', '=']),
                                 ('A = 1 Or Not Flag', ['=', 'Flag']), ('Not ((Flag))', ['Flag'])]:
            with self.subTest(condition=condition):
                line = f'If {condition} Then'
                self.assertEqual(findings(line + '\nEndIf;'),
                                 [('L7717', 1, line.index(mark) + 1) for mark in marks])

    def test_platform_condition_matrix(self):
        fixture = Path(__file__).parent / 'fixtures' / 'lint77' / 'conditions.json'
        cases = json.loads(fixture.read_text(encoding='utf-8'))
        # L7715 checks for an expression. A lone scalar has no logical operator for L7717 to check.
        scalar_controls = {'Пока 0 Цикл', 'Если Ф77 Тогда'}
        for header, compiles in cases.items():
            with self.subTest(header=header):
                end = 'КонецЦикла;' if header.startswith('Пока ') else 'КонецЕсли;'
                expected = set() if compiles or header in scalar_controls else {
                    'L7715' if header == 'Пока Цикл' else 'L7717'}
                self.assertEqual({rule for rule, _, _ in findings(header + '\n' + end)}, expected)


class CommandTests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', '-m', 'harness77', *map(str, args)],
                              capture_output=True, encoding='utf-8', timeout=30)

    def test_lint_and_run_use_the_same_rules(self):
        with tempfile.TemporaryDirectory(prefix='harness77-conditions-') as temp:
            root = Path(temp)
            stand = write_sim_stand(root, base_scenario())
            broken = '''А77 = 1;
Б77 = 2;
Если А77 = 1
КонецЕсли;
Если А77 = 1 Тогда
Иначе
ИначеЕсли Б77 = 2 Тогда
КонецЕсли;
Пока А77 = 1 ИЛИ Б77 = 2 Цикл
    Прервать;
КонецЦикла;
Пока Цикл
КонецЦикла;
Если НЕ А77 = 1 Тогда
КонецЕсли;
'''
            fixed = (broken.replace('Если А77 = 1\n', 'Если А77 = 1 Тогда\n')
                     .replace('Иначе\nИначеЕсли', 'ИначеЕсли')
                     .replace('А77 = 1 ИЛИ Б77 = 2', '(А77 = 1) ИЛИ (Б77 = 2)')
                     .replace('Пока Цикл', 'Пока 0 Цикл')
                     .replace('НЕ А77 = 1', 'НЕ (А77 = 1)'))
            for source_text, expected_exit, expected in (
                (broken, 1, [('L7715', 3, 1), ('L7716', 7, 1), ('L7717', 9, 10), ('L7717', 9, 22),
                             ('L7715', 12, 6), ('L7717', 14, 13)]),
                (fixed, 0, []),
                (fixed.replace('Пока 0 Цикл', 'Пока 0 = 1 Цикл'), 0, []),
            ):
                with self.subTest(expected_exit=expected_exit):
                    project = write_project(root, source_text=source_text)
                    source = root / 'module.1s'
                    original = source_text.replace('\n', '\r\n').encode('cp1251')
                    source.write_bytes(original)
                    lint = self.cli('lint', source, '--dialog', root / 'form.ert', '--format', 'json')
                    self.assertEqual(lint.returncode, expected_exit, lint.stderr)
                    report = json.loads(lint.stdout)
                    self.assertEqual([(d['rule'], d['line'], d['column']) for d in report['diagnostics']], expected)
                    self.assertEqual((report['errors'], report['warnings']), (len(expected), 0))

                    run = self.cli('run', '--project', project, '--stand', stand, '--output-root', root / 'runs')
                    self.assertEqual(run.returncode, expected_exit, run.stderr or run.stdout)
                    summary = json.loads(run.stdout)
                    result = json.loads((Path(summary['run_dir']) / 'run.json').read_text(encoding='utf-8'))
                    static = next(stage for stage in result['stages'] if stage['stage'] == 'static')
                    self.assertEqual(static['status'], 'failed' if expected_exit else 'passed')
                    self.assertEqual(static['diagnostics'], report['diagnostics'])
                    self.assertFalse(result['platform_checked'])  # The stand exercises orchestration in simulation.
                    self.assertEqual(source.read_bytes(), original)

    def test_rules_apply_to_global_context(self):
        module = lint77.Source('main.1s', '', 'Сообщить(1);')
        context = lint77.Source('global.1s', '', 'If 1 = 1 And 2 = 2 Then\nEndIf;')
        report = lint77.analyze([module], [context])
        self.assertEqual((report['modules'], report['global_context_modules'], report['errors']), (1, 1, 2))
        self.assertEqual([(d['path'], d['rule']) for d in report['diagnostics']],
                         [('global.1s', 'L7717'), ('global.1s', 'L7717')])


if __name__ == '__main__':
    unittest.main()
