"""Native call/return cases, symbol resolution and per-module analysis context."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77 import ert_module as ert
from harness77 import lint77
from harness77.config77 import path_tag
from stage4_fixtures import base_scenario, run, write_project, write_sim_stand
from test_ert_dialog import DIALOG, make_ert
from test_lint77_context import make_cfb, md_streams


def cli(*args):
    return subprocess.run([sys.executable, '-B', '-m', 'harness77', 'lint', *map(str, args)],
                          capture_output=True, encoding='utf-8', timeout=30)


class CallTests(unittest.TestCase):
    def test_native_examples(self):
        cases = Path(__file__).parent / 'fixtures' / 'lint77' / 'calls.json'
        for case in json.loads(cases.read_text(encoding='utf-8')):
            with self.subTest(source=case['source']):
                source = lint77.Source('test.1s', '', case['source'], dialog=frozenset())
                report = lint77.analyze([source])
                expected = [[*case['error'], 'error']] if 'error' in case else []
                self.assertEqual([[d['rule'], d['line'], d['column'], d['severity']] for d in report['diagnostics']],
                                 expected)

    def test_local_and_exported_symbols_take_precedence(self):
        external = lint77.Source('global.1s', '', 'Procedure Reset77() Export\nEndProcedure')
        local = ('Function Message(A, B, C)\nReturn A;\nEndFunction\n'
                 'X = Message(1, 2, 3);\nReset77();\nX = Reset77();\nX = Obj.Reset77();')
        src = lint77.Source('test.1s', '', local)
        self.assertEqual([(d['rule'], d['line']) for d in lint77.analyze([src], [external])['diagnostics']],
                         [('L7722', 6)])
        src.text = 'Function Reset77()\nReturn 1;\nEndFunction\nX = Reset77();'
        self.assertEqual(lint77.analyze([src], [external])['diagnostics'], [])

    def test_members_comments_literals_and_recovered_statements(self):
        code = ('Procedure Clear77()\nEndProcedure\nX = "Clear77()"; // StrLen(1,2)\n'
                'If 1=1 Then Clear77(); Else Clear77(); EndIf;\n'
                '~again: Clear77();\nX = Obj.StrLen(1,2);\nX = 1\nClear77();\n'
                'X = Clear77().Member();')
        report = lint77.analyze([lint77.Source('form.ert', 'module', code)])
        self.assertEqual([(d['rule'], d['line']) for d in report['diagnostics']], [('L7719', 7), ('L7722', 9)])

    def test_transaction_alias_uses_the_compilers_spelling(self):
        # The last call contains the Cyrillic letter с from the syntax assistant's spelling.
        code = 'CommitTransaction();\nCommitTransaction(1);\nX = CommitTransaction();\nCommitTransaсtion();'
        report = lint77.analyze([lint77.Source('test.1s', '', code)])
        self.assertEqual([(d['rule'], d['line']) for d in report['diagnostics']],
                         [('L7721', 2), ('L7722', 3), ('L7704', 4)])

    def test_lint_and_run_share_calls_and_module_context(self):
        broken = ('Процедура Сброс77()\nВозврат;\nКонецПроцедуры\n'
                  'Р77 = Сброс77();\nД77 = СтрДлина("аб", "в");')
        fixed = broken.replace('Р77 = Сброс77()', 'Сброс77()').replace('"аб", "в"', '"аб"')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            stand = write_sim_stand(root, base_scenario())
            for code, expected in [(broken, 1), (fixed, 0)]:
                with self.subTest(expected=expected):
                    project = write_project(root, source_text=code)
                    source = root / 'module.1s'
                    lint = cli(source, '--dialog', root / 'form.ert', '--format', 'json')
                    self.assertEqual(lint.returncode, expected, lint.stderr)
                    report = json.loads(lint.stdout)
                    result = run(project, stand, root / 'runs')
                    static = next(s for s in result['stages'] if s['stage'] == 'static')
                    self.assertEqual(result['exit_code'], expected)
                    self.assertEqual(static['diagnostics'], report['diagnostics'])
                    row, = report['checked_modules']
                    self.assertEqual(row['context_rules'], ['L7711'])
                    self.assertEqual(static['checked_modules'], [{**row, 'path': path_tag(source.resolve())}])


class ModuleInventoryTests(unittest.TestCase):
    def test_clean_ert_all_md_modules_and_plain_text_appear(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            txt, form, md = [root / n for n in ('plain.txt', 'clean.ert', '1Cv7.MD')]
            txt.write_text('Сообщить(1);', encoding='utf-8')
            form.write_bytes(make_ert(ert.encode_dialog(DIALOG), 'Сообщить(1);'))
            md.write_bytes(make_cfb(md_streams(TypedText__ModuleText_Number1='',
                                                Document__Document_Number238__WorkBook='',
                                                Operation__Operation_Number2__WorkBook='')))
            args = (txt, form, md)
            result = cli(*args, '--format', 'json')
            self.assertEqual(result.returncode, 2, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual((report['modules'], report['diagnostics']), (5, []))
            rows = report['checked_modules']
            self.assertEqual([(r['path'], r['module']) for r in rows], sorted((r['path'], r['module']) for r in rows))
            for row in rows:
                path, module = Path(row['path']), row['module']
                with self.subTest(path=path.name, module=module):
                    self.assertEqual(row['role'], 'input')
                    dialog = path == form or (path == md and not module.startswith('Operation/'))
                    self.assertEqual(row['dialog'], dialog)
                    self.assertEqual(row['global_module'], 'configuration' if path == md else None)
                    self.assertEqual(row['metadata'], path == md)
                    self.assertEqual(row['context_rules'],
                                     (['L7711'] if dialog else []) + (['L7712', 'L7713', 'L7714'] if path == md else []))
            rendered = cli(*args).stdout
            for row in rows:
                name = row['path'] + ('::' + row['module'] if row['module'] else '')
                self.assertIn(name + ' [исходник]', rendered)

    def test_explicit_globals_report_their_role_and_do_not_import_form_exports(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            md = root / '1Cv7.MD'
            md.write_bytes(make_cfb(md_streams(
                TypedText__ModuleText_Number1='Процедура Сброс77() Экспорт\nКонецПроцедуры',
                Document__Document_Number238__WorkBook='Процедура Чужая77() Экспорт\nКонецПроцедуры')))
            txt = root / 'main.txt'
            txt.write_text('А77 = Сброс77();\nЧужая77();', encoding='utf-8')
            for inputs in [(txt,), (txt, md)]:
                with self.subTest(inputs=inputs):
                    result = cli(*inputs, '--globals', md, '--metadata', md, '--format', 'json')
                    self.assertEqual(result.returncode, 1, result.stderr)
                    report = json.loads(result.stdout)
                    self.assertEqual([d['rule'] for d in report['diagnostics']], ['L7722', 'L7704'])
                    rows = report['checked_modules']
                    target, = [r for r in rows if r['path'] == str(txt.resolve())]
                    self.assertEqual((target['global_module'], target['context_rules']),
                                     ('configuration', ['L7712', 'L7713', 'L7714']))
                    global_row, = [r for r in rows if r['module'].startswith('TypedText/')]
                    if md in inputs:
                        self.assertEqual(global_row['role'], 'input')
                    else:
                        self.assertEqual((len(rows), global_row['role'], global_row['context_rules']),
                                         (2, 'global_context', []))

    def test_text_globals_are_partial_and_own_md_variables_stay_in_their_base(self):
        global_ = lint77.Source('a.md', 'global', 'Перем Версия77 Экспорт;', True, frozenset())
        form = lint77.Source('b.md', 'form', 'Р77 = Версия77;', dialog=frozenset())
        context = lint77.Source('exports.1s', '', '')
        report = lint77.analyze([global_, form], [context])
        row, = [r for r in report['checked_modules'] if r['path'] == form.path]
        self.assertEqual((row['global_module'], row['context_rules']), ('text', ['L7711']))
        self.assertEqual([(d['path'], d['rule'], d['severity']) for d in report['diagnostics']],
                         [('b.md', 'L7711', 'warning')])


if __name__ == '__main__':
    unittest.main()
