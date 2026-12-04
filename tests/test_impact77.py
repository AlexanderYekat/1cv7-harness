"""Change impact across actual 1Cv7.MD/ERT containers, without starting 1C."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import cli, ert_module, impact77
from test_lint77 import make_ert
from test_lint77_attributes import ATTRIBUTE_TEXT, record
from test_lint77_context import make_cfb, md_streams
from test_metadata77 import make_md


FIELD = record(13026, 'Договор', 'O')
BEFORE = (ATTRIBUTE_TEXT.replace('"Выписка"', '"Счет"')
          .replace(record(13026, 'Основание', 'O'), FIELD)
          .replace(record(68, 'Срок', 'D', size=17), record(68, 'Договор', 'D', size=17)))
AFTER = BEFORE.replace(',\r\n' + FIELD, '')
PRINT = ('Процедура Печать()\r\n'
         '    Док = СоздатьОбъект("Документ.Счет");\r\n'
         '    Сообщить(Док.договор);\r\n'
         '    Сообщить(Док.СтараяОпечатка);\r\n'
         'КонецПроцедуры\r\n')


class ImpactTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='impact77-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.before = self.root / 'before.MD'
        self.after = self.root / 'after.MD'
        self.before.write_bytes(make_md(BEFORE))
        self.after.write_bytes(make_md(AFTER))
        self.forms = self.root / 'ExtForms'
        self.forms.mkdir()
        self.form = self.forms / 'Печать.ert'
        self.form.write_bytes(make_ert(PRINT))

    def command(self, *paths, fmt='json'):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main(['impact', '--before', str(self.before), '--after', str(self.after),
                               '--format', fmt, *map(str, paths)])
        return status, out.getvalue(), err.getvalue()

    def test_removed_attribute_links_to_an_unchanged_ert(self):
        nested = self.forms / 'Прочие'
        nested.mkdir()
        other = nested / 'Справочник.ert'
        other.write_bytes(make_ert(PRINT.replace('Документ.Счет', 'Справочник.Договоры')))
        original = {p: p.read_bytes() for p in (self.before, self.after, self.form, other)}
        result = self.command(self.forms, self.form)
        status, out, err = result
        self.assertEqual((status, err), (1, ''))
        report = json.loads(out)
        for label, path in (('before', self.before), ('after', self.after)):
            self.assertEqual(report[label]['sha256'], hashlib.sha256(original[path]).hexdigest())
        self.assertEqual((report['modules'], report['affected_modules']), (2, 1))
        self.assertEqual(report['changes'], [{
            'kind': 'attribute_removed', 'object_class': 'Документ', 'object_name': 'Счет',
            'attribute': 'Договор', 'uses': [{
                'path': str(self.form.resolve()), 'module': 'MD Programm text', 'procedure': 'Печать',
                'line': 3, 'column': 18, 'expression': 'Док.договор',
            }],
        }])
        self.assertEqual(self.command(self.form, self.forms), result)
        status, out, err = self.command(self.forms, fmt='text')
        self.assertEqual((status, err), (1, ''))
        self.assertIn('Документ.Счет.Договор', out)
        self.assertIn('::MD Programm text:3:18', out)
        self.assertEqual(original, {p: p.read_bytes() for p in original})

    def test_fixed_client_and_identical_or_case_only_snapshots(self):
        self.form.write_bytes(make_ert(PRINT.replace('Док.договор', 'Док.Сумма')))
        status, out, _ = self.command(self.forms)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)['changes'][0]['uses'], [])
        self.form.write_bytes(make_ert(PRINT))
        for text in (BEFORE, BEFORE.replace('"Счет"', '"сЧеТ"').replace('"Договор"', '"ДОГОВОР"')):
            self.after.write_bytes(make_md(text))
            status, out, _ = self.command(self.forms)
            self.assertEqual(status, 0)
            self.assertEqual(json.loads(out)['changes'], [])

    def test_scenarios_for_purchase_book_and_unassigned_file_with_same_name(self):
        def purchase_book(text):
            return text.replace('Счет', 'ЗаписьКнигиПокупок').replace('Договор"', 'ДатаОприходования"')

        self.before.write_bytes(make_md(purchase_book(BEFORE)))
        self.after.write_bytes(make_md(purchase_book(AFTER)))
        self.form.unlink()
        book = self.forms / 'КнигаПокупок.ert'
        book.write_bytes(make_ert(PRINT.replace('Счет', 'ЗаписьКнигиПокупок')
                                  .replace('Док.договор', 'Док.ДатаОприходования')))
        other = self.forms / 'Архив' / book.name
        other.parent.mkdir()
        other.write_bytes(book.read_bytes())
        suite = self.root / 'suite.toml'
        header = 'schema_version=1\n[suite]\nid="Регрессия"\n'
        scenarios = ['[[scenarios]]\nid="Печать"\nproject="print.toml"\n',
                     '[[scenarios]]\nid="Выгрузка"\nproject="export.toml"\n']
        sources = 'sources=["ExtForms/КнигаПокупок.ert", "ExtForms/Архив/../КнигаПокупок.ert"]\n'
        suite.write_text(header + ''.join(scenario + sources for scenario in scenarios), encoding='utf-8')
        status, out, err = self.command('--suite', suite, self.forms, book)
        self.assertEqual((status, err), (1, ''))
        report = json.loads(out)
        self.assertEqual(report['changes'][0]['attribute'], 'ДатаОприходования')
        self.assertEqual(report['affected_modules'], 2)
        selection = report['scenario_selection']
        self.assertEqual(selection['suite'], str(suite.resolve()))
        rows = {Path(row['path']): row['scenarios'] for row in selection['files']}
        self.assertEqual(rows, {book.resolve(): [
            {'id': 'Печать', 'project': str(suite.resolve().parent / 'print.toml')},
            {'id': 'Выгрузка', 'project': str(suite.resolve().parent / 'export.toml')},
        ], other.resolve(): []})
        status, out, _ = self.command('--suite', suite, self.forms, fmt='text')
        self.assertIn('сценарий «Печать»', out)
        self.assertIn(f'{other.resolve()} — сценарий не задан', out)

        suite.write_text(header + ''.join(scenarios), encoding='utf-8')
        status, out, err = self.command('--suite', suite, book)
        self.assertEqual((status, err), (1, ''))
        self.assertEqual(json.loads(out)['scenario_selection']['files'],
                         [{'path': str(book.resolve()), 'scenarios': []}])
        self.assertNotIn('scenario_selection', json.loads(self.command(book)[1]))
        self.after.write_bytes(self.before.read_bytes())
        status, out, err = self.command('--suite', suite, self.forms)
        self.assertEqual((status, err), (0, ''))
        self.assertEqual(json.loads(out)['scenario_selection']['files'], [])

    def test_invalid_scenario_sources_report_an_input_error(self):
        suite = self.root / 'suite.toml'
        for invalid in ('"Печать.ert"', '[1]', '[""]'):
            with self.subTest(sources=invalid):
                suite.write_text('schema_version=1\n[suite]\nid="checks"\n[[scenarios]]\n'
                                 f'id="print"\nproject="project.toml"\nsources={invalid}\n', encoding='utf-8')
                status, out, err = self.command('--suite', suite, self.forms)
                self.assertEqual((status, out), (2, ''))
                self.assertIn('sources', json.loads(err)['fatal_error'])

    def test_selected_suite_links_results_and_checks_the_platform_protocol(self):
        from harness77 import suite77
        from harness77.config77 import load_stand
        from harness77.report77 import file_evidence
        from stage4_fixtures import base_scenario, write_project, write_sim_stand

        project = write_project(self.root / 'check')
        stand = load_stand(write_sim_stand(self.root, base_scenario()))
        manifest = self.root / 'suite.toml'
        manifest.write_text('schema_version=1\n[suite]\nid="suite"\n'
                            '[[scenarios]]\nid="Print"\nproject="check/project.toml"\n'
                            'sources=["ExtForms/Печать.ert"]\n'
                            '[[scenarios]]\nid="Other"\nproject="absent.toml"\n'
                            'sources=["ExtForms/Печать.ert"]\n', encoding='utf-8')
        self.assertEqual(project.name, 'project.toml')
        suite = suite77.load_suite(manifest)
        with self.assertRaises(ValueError):
            suite77.execute(suite, stand, output_root=self.root/'output', scenario_ids=['typo'])
        saved = suite77.execute(suite, stand, output_root=self.root/'output', scenario_ids=['print'])
        self.assertEqual(saved['inputs']['selected_scenarios'], ['Print'])
        self.assertEqual(saved['status'], 'passed')
        path = Path(saved['suite_dir']) / 'suite.json'

        def check():
            return self.command('--suite', manifest, '--suite-report', path, self.form)

        status, out, err = check()
        self.assertEqual((status, err), (1, ''))
        first, second = json.loads(out)['scenario_selection']['execution']['scenarios']
        self.assertEqual((first['status'], first['platform_checked'], first['after_tested']), ('passed', False, None))
        self.assertEqual((second['status'], second['run']), ('not_run', None))
        run_path = Path(first['run'])
        run = json.loads(run_path.read_text(encoding='utf-8'))
        run.update(platform_checked=True)
        run['platform']['backend'] = 'native'
        stage = next(s for s in run['stages'] if s['stage'] == 'platform_check')
        stage['base_copy'] = {'md_sha256': hashlib.sha256(self.after.read_bytes()).hexdigest()}
        protocol = run_path.parent / 'platform-result.json'
        protocol.write_text(json.dumps({'run_id': run['run_id'], 'ert_sha256': run['artifact']['sha256'],
                                        'platform_checked': True}), encoding='utf-8')
        run['platform_protocol'] = file_evidence(protocol, root=run_path.parent, complete=True)
        run_path.write_text(json.dumps(run), encoding='utf-8')
        row = saved['scenarios'][0]
        row.update(platform_checked=True)
        row['report'].update({k: v for k, v in file_evidence(run_path, complete=True).items() if k != 'path'})
        path.write_text(json.dumps(saved), encoding='utf-8')
        row = json.loads(check()[1])['scenario_selection']['execution']['scenarios'][0]
        self.assertTrue(row['after_tested'])
        self.assertTrue(row['protocol']['recorded_hash_verified'])
        self.assertEqual(row['protocol']['sha256'], hashlib.sha256(protocol.read_bytes()).hexdigest())
        protocol.write_text(protocol.read_text(encoding='utf-8') + '\n', encoding='utf-8')
        self.assertEqual(check()[0], 2)
        run_path.write_bytes(b'{}')
        self.assertEqual(check()[0], 2)

    def test_guard_unknown_type_and_literals(self):
        text = ('Док = СоздатьОбъект("Документ.Счет");\n'
                'Если Метаданные.Документ("Счет").РеквизитШапки("Договор").Выбран() = 1 Тогда\n'
                '    Х = Док.Договор;\nКонецЕсли;\n'
                'Произвольный = ПолучитьОбъект77();\nХ = Произвольный.Договор;\n'
                'Сообщить("Док.Договор"); // Док.Договор')
        self.form.write_bytes(make_ert(text))
        status, out, _ = self.command(self.forms)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)['changes'][0]['uses'], [])

    def test_reference_chain_in_cp1251_text(self):
        self.after.write_bytes(make_md(BEFORE.replace('"Должность"', '"ДолжностьНовая"')))
        module = self.root / 'печать.txt'
        module.write_bytes('Док = СоздатьОбъект("Документ.Счет");\r\nХ = Док.Сотрудник.Должность;'.encode('cp1251'))
        report = impact77.compare(self.before, self.after, [module])
        change, = report['changes']
        self.assertEqual((change['object_class'], change['object_name'], change['attribute']),
                         ('Справочник', 'Сотрудники', 'Должность'))
        use, = change['uses']
        self.assertEqual((use['procedure'], use['module'], use['expression'], use['line'], use['column']),
                         (None, '', 'Док.Сотрудник.Должность', 2, 19))

    def test_register_resource_used_in_two_internal_modules(self):
        self.after.write_bytes(make_md(BEFORE.replace('"Количество"', '"Остаток"')))
        code = ('Функция Остаток77()\nРег = СоздатьОбъект("Регистр.ОстаткиТоваров");\n'
                'Возврат Рег.Количество;\nКонецФункции')
        modules = ['A/MD Programm text', 'B/MD Programm text']
        self.form.write_bytes(make_cfb({name: ert_module.compress_module(code.encode('cp1251'))
                                        for name in modules}))
        suite = self.root / 'suite.toml'
        suite.write_text('schema_version=1\n[suite]\nid="Регистры"\n[[scenarios]]\nid="Остатки"\n'
                         'project="register.toml"\nsources=["ExtForms/Печать.ert", "другая.ert"]\n',
                         encoding='utf-8')
        report = impact77.compare(self.before, self.after, [self.form], suite=suite)
        self.assertEqual((report['modules'], report['affected_modules']), (2, 2))
        change, = report['changes']
        self.assertEqual((change['object_class'], change['object_name'], change['attribute']),
                         ('Регистр', 'ОстаткиТоваров', 'Количество'))
        self.assertEqual([(site['module'], site['procedure']) for site in change['uses']],
                         [(name, 'Остаток77') for name in modules])
        file, = report['scenario_selection']['files']
        self.assertEqual(file['path'], str(self.form.resolve()))
        self.assertEqual([scenario['id'] for scenario in file['scenarios']], ['Остатки'])

    def test_enabling_type_inference_is_not_a_broken_old_reference(self):
        streams = md_streams(TypedText__ModuleText_Number1='Перем Док Экспорт;')
        streams['Metadata/Main MetaData Stream'] = ert_module.encode_dialog(BEFORE)
        self.before.write_bytes(make_cfb(streams))
        status, out, _ = self.command(self.form)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out)['changes'][0]['uses'], [])

    def test_malformed_snapshots_and_external_inputs_are_fatal(self):
        for bad in (self.before, self.after, self.form):
            with self.subTest(path=bad):
                original = bad.read_bytes()
                bad.write_bytes(b'invalid')
                status, out, err = self.command(self.forms)
                self.assertEqual((status, out), (2, ''))
                self.assertTrue(json.loads(err)['fatal_error'])
                bad.write_bytes(original)
        status, out, err = self.command(self.before)
        self.assertEqual((status, out), (2, ''))
        self.assertIn('--before', json.loads(err)['fatal_error'])
