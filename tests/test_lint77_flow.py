import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77 import lint77
from stage4_fixtures import base_scenario, write_project, write_sim_stand
from test_lint77_attributes import metadata


DOC = 'Док = СоздатьОбъект("Документ.Выписка");'
BANK = 'Спр = СоздатьОбъект("Справочник.Контрагенты");'


def diagnostics(text, md=None):
    src = lint77.Source('module.1s', '', text, dialog=frozenset(), metadata=md)
    return lint77.analyze([src])['diagnostics']


def locations(text, rules, md=None):
    return [(d['rule'], d['severity'], d['line'], d['column'])
            for d in diagnostics(text, md) if d['rule'] in rules]


class ReachingValuesTests(unittest.TestCase):
    def test_native_syntax_matrix(self):
        fixture = Path(__file__).parent / 'fixtures/lint77/flow-syntax.json'
        for body, column in json.loads(fixture.read_text(encoding='utf8')):
            with self.subTest(body=body):
                text = f'Процедура Проба77(А)\n{body}\nКонецПроцедуры'
                errors = [(d['rule'], d['line'], d['column']) for d in diagnostics(text)
                          if d['severity'] == 'error']
                self.assertEqual(errors, [('L7723', 2, column)] if column else [])

    def test_plain_copy_and_reassignment_keep_distinct_values(self):
        text = '\n'.join([DOC, 'Копия = (Док);', 'Другая = Копия;', BANK, 'Копия = Спр;',
                          'Х = Другая.Сумма + Копия.ИНН;', 'Х = Другая.Нет;', 'Х = Копия.Нет;'])
        self.assertEqual(locations(text, {'L7714'}, metadata()), [
            ('L7714', 'warning', 7, 12), ('L7714', 'warning', 8, 11)])

    def test_branch_union_and_return(self):
        text = '\n'.join(['Процедура П(Ф77)', DOC, BANK,
                          'Если Ф77 = 1 Тогда В77 = Док; Иначе В77 = Спр; КонецЕсли;',
                          'Х = В77.Нет;', 'Х = В77.ИНН;', 'КонецПроцедуры'])
        issues = [d for d in diagnostics(text, metadata()) if d['rule'] == 'L7714']
        self.assertEqual([(d['line'], d['column']) for d in issues], [(5, 9), (6, 9)])
        self.assertIn('Документ.Выписка', issues[0]['message'])
        self.assertIn('Справочник.Контрагенты', issues[0]['message'])
        self.assertEqual(locations(text.replace('В77 = Док;', 'Возврат;'), {'L7714'}, metadata()),
                         [('L7714', 'warning', 5, 9)])

    def test_unknown_receiver_and_by_reference(self):
        text = '\n'.join(['Процедура П(Ф77)', DOC,
                          'Если Ф77 = 1 Тогда Копия = Док; Иначе Копия = Ф77; КонецЕсли;',
                          'Х = Копия.Нет;', 'В77 = Док; Ф77.Заполнить(В77); Х = В77.Нет;', 'КонецПроцедуры'])
        self.assertEqual(locations(text, {'L7714'}, metadata()), [])

    def test_reaching_assignment_across_nested_branches_and_return(self):
        text = ('Функция П(Ф77, Б77)\nЕсли Ф77 = 1 Тогда\n'
                'Если Б77 = 1 Тогда Х77 = 5; Иначе Возврат 1; КонецЕсли;\n'
                'ИначеЕсли Б77 = 2 Тогда Возврат 2;\nКонецЕсли;\nВозврат Х77;\nКонецФункции')
        self.assertEqual(locations(text, {'L7724'}), [('L7724', 'warning', 6, 9)])
        self.assertEqual(locations(text.replace('Возврат 2;', 'Возврат 2; Иначе Х77 = 3;'), {'L7724'}), [])
        self.assertEqual(locations(text.replace('Если Ф77', 'Х77 = 0; Если Ф77'), {'L7724'}), [])
        self.assertEqual(locations(text.replace('Возврат Х77;', 'Возврат ТипЗначения(Х77);'), {'L7724'}), [])

    def test_return_on_only_assignment_path(self):
        text = ('Процедура П(Ф77)\nЕсли Ф77 = 1 Тогда Х = 7; Возврат; КонецЕсли;\n'
                'Сообщить(Х); КонецПроцедуры')
        self.assertEqual(locations(text, {'L7724'}), [('L7724', 'warning', 3, 10)])
        self.assertEqual(locations(text.replace('Х = 7; Возврат;', 'Х = 7; Иначе Возврат;'), {'L7724'}), [])

    def test_static_query_arguments_keep_source_location(self):
        text = ('З = СоздатьОбъект("Запрос");\nТ = "// источник\n  |Б77 = ; Группировка Б77;";\n'
                'Х = З.Выполнить(Т);\nХ = З.Выполнить("Б = ;");')
        self.assertEqual(locations(text, {'L7725'}), [('L7725', 'warning', 3, 8),
                                                       ('L7725', 'warning', 5, 20)])
        self.assertEqual(locations(text.replace('Б77 = ;', 'Б77 = Справочник.Банки.ТекущийЭлемент;')
                                   .replace('"Б = ;"', 'Т + "Б = ;"'), {'L7725'}), [])
        self.assertEqual(locations(text.replace('"Запрос"', '"ТаблицаЗначений"'), {'L7725'}), [])

    def test_query_literal_concatenation_comments_and_escaped_quotes(self):
        text = ('Q = CreateObject("Запрос");\n'
                'X = Q.Execute("А " + "= " + ";");\n'
                'X = Q.Execute("Условие(К = ""Б = ;""); // В = ;");')
        self.assertEqual(locations(text, {'L7725'}), [('L7725', 'warning', 2, 23)])

    def test_correlated_guard_and_literal_conditions(self):
        text = ('Процедура П(Ф77)\nЕсли Ф77 = 1 Тогда Х = 7; КонецЕсли;\n'
                'Если Ф77 = 1 Тогда Сообщить(Х); КонецЕсли;\nКонецПроцедуры')
        self.assertEqual(locations(text, {'L7724'}), [])
        text = ('Процедура П()\nЕсли 1 = 1 Тогда Х = 7; КонецЕсли;\nСообщить(Х);\nКонецПроцедуры')
        self.assertEqual(locations(text, {'L7724'}), [])
        self.assertEqual(locations(text.replace('1 = 1', '0 = 1'), {'L7724'}), [('L7724', 'warning', 3, 10)])

    def test_conditional_expression_observes_only_its_selected_value(self):
        text = ('Функция П(Ф77)\nЕсли Ф77 = 2 Тогда Кратность = 2; КонецЕсли;\n'
                'Возврат ?(Ф77 = 2, 1 / Кратность, 1);\nКонецФункции')
        self.assertEqual(locations(text, {'L7724'}), [])
        self.assertEqual(locations(text.replace('?(Ф77', '?(Кратность'), {'L7724'}),
                         [('L7724', 'warning', 3, 11)])

    def test_documented_data_correlations_in_reports(self):
        cases = [
            # Successful setup or a recovery assignment. The flag and the
            # exception edge carry related information that a join forgets.
            ('Ф = 0;\nПопытка Х = Объект.Метод(); Исключение Ф = 1; КонецПопытки;\n'
             'Если Ф = 1 Тогда Х = 7; КонецЕсли;\nСообщить(Х);', 4, 10),
            # The application supplies group numbers >= 0. The module has
            # no type/range declaration from which lint could establish this.
            ('Пред = -1;\nПока Объект.Следующая() = 1 Цикл\n'
             'Если Пред <> Объект.Группа Тогда Итог = 0; Пред = Объект.Группа; КонецЕсли;\n'
             'Итог = Итог + 1;\nКонецЦикла;', 4, 8),
        ]
        for text, line, column in cases:
            with self.subTest(text=text):
                self.assertEqual(locations(text, {'L7724'}), [('L7724', 'warning', line, column)])

    def test_forward_jump_skips_assignment_and_diagnostics_in_dead_code(self):
        text = '\n'.join([DOC, 'Перейти ~Дальше;', 'Копия = Док; Х = Копия.Нет;',
                          '~Дальше: Копия = Док; Х = Копия.Нет;'])
        self.assertEqual(locations(text, {'L7714'}, metadata()), [('L7714', 'warning', 4, 33)])

    def test_syntax_recovery_and_repaired_module(self):
        broken = ('Процедура П(Ф77)\nХ = (2;\nЕсли Ф77 + Тогда КонецЕсли;\n'
                  'Для Н = 1 По Цикл КонецЦикла;\nПерейти ~НеТуда;\nХ = 1 * * 2;\nКонецПроцедуры')
        self.assertEqual(locations(broken, {'L7702', 'L7723'}), [
            ('L7702', 'error', 2, 5), ('L7723', 'error', 3, 10), ('L7723', 'error', 4, 11),
            ('L7723', 'error', 5, 10), ('L7723', 'error', 6, 9)])
        fixed = (broken.replace('(2;', '(2);').replace('Ф77 +', 'Ф77 = 1').replace('По Цикл', 'По 2 Цикл')
                 .replace('~НеТуда;', '~М; ~М:').replace('* * 2', '* (-2)'))
        self.assertEqual(diagnostics(fixed), [])

    def test_lint_run_static_positions_return_code_and_source_bytes(self):
        def cli(*args):
            return subprocess.run([sys.executable, '-B', '-m', 'harness77', *map(str, args)],
                                  capture_output=True, encoding='utf8', timeout=60)

        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            stand = write_sim_stand(root, base_scenario())
            for defect, code in [(' + ', 1), (' = 1 ', 0)]:
                text = ('Функция П77(Ф77)\nЕсли Ф77' + defect + 'Тогда Х77 = 7; КонецЕсли;\n'
                        'Возврат Х77;\nКонецФункции')
                project = write_project(root, source_text=text)
                source = root / 'module.1s'
                original = text.replace('\n', '\r\n').encode('cp1251')
                source.write_bytes(original)
                lint = cli('lint', source, '--dialog', root / 'form.ert', '--format', 'json')
                run = cli('run', '--project', project, '--stand', stand, '--output-root', root / 'runs')
                self.assertEqual((lint.returncode, run.returncode), (code, code), run.stderr)
                expected = json.loads(lint.stdout)['diagnostics']
                result = json.loads((Path(json.loads(run.stdout)['run_dir'])/'run.json').read_text(encoding='utf8'))
                stage = next(s for s in result['stages'] if s['stage'] == 'static')
                self.assertEqual(stage['diagnostics'], expected)
                self.assertIn('L7724', {d['rule'] for d in expected})
                self.assertEqual(source.read_bytes(), original)
