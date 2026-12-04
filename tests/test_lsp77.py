"""Exercise the stdio entry point with the same document and context as lint."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77.ert_module import encode_dialog
from harness77.md77 import extract as extract_md
from test_ert_dialog import DIALOG, make_ert
from test_lint77 import make_ert as make_ert_module
from test_lint77_attributes import ATTRIBUTE_TEXT
from test_lint77_context import make_cfb, md_streams
from test_metadata77 import make_md
from test_references77 import ERT, FORM, METADATA


def frame(message):
    body = json.dumps(message, ensure_ascii=False).encode('utf-8')
    return f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body


def rpc(method, **fields):
    return {'jsonrpc': '2.0', 'method': method, **fields}


def opened(uri, version, text):
    return rpc('textDocument/didOpen', params={'textDocument': {
        'uri': uri, 'languageId': '1s', 'version': version, 'text': text}})


def changed(uri, version, text):
    return rpc('textDocument/didChange', params={'textDocument': {'uri': uri, 'version': version},
                                               'contentChanges': [{'text': text}]})


def definition(request_id, uri, line, character):
    return rpc('textDocument/definition', id=request_id, params={
        'textDocument': {'uri': uri}, 'position': {'line': line, 'character': character}})


def references(request_id, uri, line, character, *, include_declaration=False):
    return rpc('textDocument/references', id=request_id, params={
        'textDocument': {'uri': uri}, 'position': {'line': line, 'character': character},
        'context': {'includeDeclaration': include_declaration}})


def preview_rename(request_id, uri, line, character, new_name):
    return rpc('workspace/executeCommand', id=request_id, params={
        'command': 'harness77.previewRename', 'arguments': [{
            'textDocument': {'uri': uri}, 'position': {'line': line, 'character': character}, 'newName': new_name,
        }]})


def location(uri, line, column, name):
    return {'uri': uri, 'range': {'start': {'line': line, 'character': column},
                                  'end': {'line': line, 'character': column + len(name)}}}


def session(messages, *options, expected_exit=0):
    result = subprocess.run([sys.executable, '-B', '-m', 'harness77', 'lsp', *map(str, options)],
                            input=b''.join(m if isinstance(m, bytes) else frame(m) for m in messages),
                            capture_output=True, timeout=25)
    if result.returncode != expected_exit:
        raise AssertionError((result.returncode, result.stderr.decode('utf-8')))
    output = io.BytesIO(result.stdout)
    replies = []
    while header := output.readline():
        size = int(header.removeprefix(b'Content-Length: '))
        if output.readline() != b'\r\n':
            raise AssertionError('Missing separator after Content-Length')
        replies.append(json.loads(output.read(size)))
    return replies


def purchase_book_sources(root):
    md = root / '1Cv7.MD'
    streams = md_streams(Document__Document_Number238__WorkBook=FORM,
                         Document__Document_Number239__WorkBook=FORM)
    streams['Metadata/Main MetaData Stream'] = encode_dialog(METADATA)
    md.write_bytes(make_cfb(streams))
    source_dir = root / 'Исходники MD'
    extract_md(md, source_dir)
    form = source_dir / 'Документ' / 'ЗаписьКнигиПокупок' / 'Форма.1s'
    other = source_dir / 'Документ' / 'СчетФактураПолученный' / 'Форма.1s'
    ert = root / 'Книга покупок.ert'
    ert.write_bytes(make_ert_module(ERT))
    text_file = root / 'Модуль обработки.1s'
    text_file.write_bytes(ERT.encode('cp1251'))
    return form, other, text_file, ['--metadata', md, '--md-sources', source_dir, '--ert-source', ert, text_file]


START = rpc('initialize', id=1, params={'capabilities': {}})
END = [rpc('shutdown', id='end'), rpc('exit')]


class LspTests(unittest.TestCase):
    def test_unsaved_changes_match_cli_in_utf16_then_clear(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            module = root / 'Модуль с пробелом.1s'
            uri = module.as_uri()
            clean = 'Процедура Проба77()\r\n    А = "😀";\r\n    Б = 2;\r\nКонецПроцедуры\r\n'
            broken = clean.replace('"😀";', '"😀"')
            module.write_bytes(clean.encode('utf-8'))
            copy = root / 'for-lint.1s'
            copy.write_bytes(broken.encode('utf-8'))
            cli = subprocess.run([sys.executable, '-B', '-m', 'harness77', 'lint', str(copy), '--format', 'json'],
                                 capture_output=True, timeout=25)
            self.assertEqual(cli.returncode, 1)
            finding, = json.loads(cli.stdout)['diagnostics']
            replies = session([START, rpc('initialized', params={}), opened(uri, 1, clean),
                               changed(uri, 2, broken), changed(uri, 3, clean),
                               rpc('textDocument/didClose', params={'textDocument': {'uri': uri}}), *END])
            self.assertEqual(module.read_bytes(), clean.encode('utf-8'))
        capabilities = replies[0]['result']['capabilities']
        self.assertEqual(capabilities['positionEncoding'], 'utf-16')
        self.assertEqual(capabilities['textDocumentSync'], {'openClose': True, 'change': 1})
        events = replies[1:-1]
        self.assertTrue(all(m['method'] == 'textDocument/publishDiagnostics' for m in events))
        self.assertEqual([m['params'].get('version') for m in events], [1, 2, 3, None])
        self.assertTrue(all(m['params']['uri'] == uri for m in events))
        self.assertEqual([len(m['params']['diagnostics']) for m in events], [0, 1, 0, 0])
        diagnostic, = events[1]['params']['diagnostics']
        self.assertEqual((diagnostic['code'], diagnostic['severity'], diagnostic['message']),
                         (finding['rule'], 1, finding['message']))
        self.assertEqual(finding['rule'], 'L7719')
        line = finding['line'] - 1
        prefix = broken.splitlines()[line][:finding['column'] - 1]
        start = {'line': line, 'character': len(prefix.encode('utf-16-le')) // 2}
        self.assertEqual(diagnostic['range'], {'start': start, 'end': start})
        self.assertEqual(replies[-1], {'jsonrpc': '2.0', 'id': 'end', 'result': None})

    def test_document_context_and_severity_match_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            module = root / 'form.1s'
            text = ('Процедура Проверить()\n    ИзГлобального(); Разрешено(); Неизвестная77();\n'
                    '    Док = СоздатьОбъект("Документ.Выписка"); Сообщить(Док.Опечатка77);\nКонецПроцедуры')
            module.write_bytes(text.encode('cp1251'))
            context = root / 'global.1s'
            context.write_text('Процедура ИзГлобального() Экспорт\nКонецПроцедуры\n', encoding='utf-8')
            md = root / 'base.MD'
            md.write_bytes(make_md(ATTRIBUTE_TEXT))
            form = root / 'form.ert'
            form.write_bytes(make_ert(encode_dialog(DIALOG)))
            for strict in ([], ['--strict']):
                args = ['--globals', str(context), '--metadata', str(md), '--dialog', str(form),
                        '--allow', 'Разрешено', *strict]
                cli = subprocess.run([sys.executable, '-B', '-m', 'harness77', 'lint', str(module),
                                      *args, '--format', 'json'], capture_output=True, timeout=25)
                rows = json.loads(cli.stdout)['diagnostics']
                self.assertEqual({row['rule'] for row in rows}, {'L7704', 'L7714'})
                replies = session([START, opened(module.as_uri(), 1, text), *END], *args)
                actual = replies[1]['params']['diagnostics']
                self.assertEqual([(d['code'], d['severity'], d['range']['start'], d['message']) for d in actual],
                                 [(r['rule'], 1 if r['severity'] == 'error' else 2,
                                   {'line': r['line'] - 1, 'character': r['column'] - 1}, r['message']) for r in rows])

    def test_document_lifetimes_and_request_order(self):
        a, b = 'untitled:one', 'untitled:two'
        bad, good = 'А = ;', 'А = 1;'
        replies = session([rpc('example', id='early'), START, opened(a, 4, bad), opened(b, 1, bad),
                           changed(a, 3, good), changed(b, 2, good),
                           rpc('textDocument/didClose', params={'textDocument': {'uri': a}}),
                           changed(a, 5, bad), opened(a, 1, good), rpc('unknown', id=3),
                           rpc('shutdown', id=4), rpc('shutdown', id=5), rpc('exit')])
        events = [r['params'] for r in replies if 'method' in r]
        self.assertEqual([(e['uri'], e.get('version'), len(e['diagnostics'])) for e in events],
                         [(a, 4, 1), (b, 1, 1), (b, 2, 0), (a, None, 0), (a, 1, 0)])
        self.assertEqual([r['error']['code'] for r in replies if 'error' in r], [-32002, -32601, -32600])
        self.assertEqual(session([rpc('exit')], expected_exit=1), [])

    def test_bad_body_recovers_at_next_frame_and_short_input_stops(self):
        replies = session([b'content-length: 1\r\nContent-Type: application/vscode-jsonrpc; charset=utf-8\r\n\r\n{',
                           START, *END])
        self.assertEqual(replies[0]['error']['code'], -32700)
        self.assertIn('capabilities', replies[1]['result'])
        self.assertEqual(session([b'Content-Length: 7\r\n\r\n{}'], expected_exit=2), [])

    def test_definition_follows_unsaved_implementation_and_skips_non_calls(self):
        uri = 'untitled:Модуль'
        text = ('Процедура Проверить() Далее;\r\n'
                'Процедура Вызов()\r\n'
                '    Сообщить("😀"); пРОВерить();\r\n'
                '    Объект.Проверить();\r\n'
                '    Сообщить("Проверить()"); // Проверить()\r\n'
                '    Сообщить(Проверить);\r\n'
                'КонецПроцедуры\r\n'
                'Процедура Проверить()\r\n'
                'КонецПроцедуры\r\n')
        edited = text.replace('Процедура Проверить()\r\n', '\r\nПроцедура Проверить()\r\n')
        column = len('    Сообщить("😀"); '.encode('utf-16-le')) // 2
        replies = session([
            START, opened(uri, 1, text),
            definition('call', uri, 2, column + 2),
            definition('forward', uri, 0, 12),
            definition('member', uri, 3, 12),
            definition('string', uri, 4, 15),
            definition('comment', uri, 4, 32),
            definition('variable', uri, 5, 13),
            definition('builtin', uri, 2, 6),
            definition('invalid', uri, 2, -1),
            changed(uri, 2, edited), definition('edited', uri, 2, column),
            rpc('textDocument/didClose', params={'textDocument': {'uri': uri}}),
            definition('closed', uri, 2, column), *END])
        by_id = {row['id']: row for row in replies if 'id' in row}
        self.assertTrue(by_id[1]['result']['capabilities']['definitionProvider'])
        self.assertEqual(by_id['invalid']['error']['code'], -32602)
        for key, line in (('call', 7), ('forward', 7), ('edited', 8)):
            self.assertEqual(by_id[key]['result'], location(uri, line, 10, 'Проверить'))
        for key in ('member', 'string', 'comment', 'variable', 'builtin', 'closed'):
            self.assertIsNone(by_id[key]['result'], key)

    def test_definition_uses_exported_globals_and_prefers_local_implementation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            global_path = root / 'Глобальный модуль.1s'
            global_text = ('Процедура Общая() Экспорт\r\nКонецПроцедуры\r\n'
                           'Процедура Закрытая()\r\nКонецПроцедуры\r\n')
            originals = global_text.encode('cp1251')
            global_path.write_bytes(originals)
            another = root / 'another.1s'
            another.write_text('Процедура Дубль() Экспорт\nКонецПроцедуры', encoding='utf-8')
            md = root / 'base.MD'
            md.write_bytes(make_cfb(md_streams(TypedText__ModuleText_Number1=(
                'Процедура Дубль() Экспорт\nКонецПроцедуры\n'
                'Процедура ТолькоВMD() Экспорт\nКонецПроцедуры'))))
            uri, globals_uri = (root / 'Клиент.1s').as_uri(), global_path.as_uri()
            text = 'Общая();\nЗакрытая();\nДубль();\nТолькоВMD();\n'
            local = ('Процедура Общая()\nКонецПроцедуры\n'
                     'Процедура Общая() Далее;\n' + text)
            replies = session([
                START, opened(uri, 1, text),
                definition('external', uri, 0, 0),
                definition('private', uri, 1, 0),
                definition('ambiguous', uri, 2, 0),
                definition('binary', uri, 3, 0),
                opened(globals_uri, 1, '\r\n' + global_text),
                definition('open', uri, 0, 0),
                rpc('textDocument/didClose', params={'textDocument': {'uri': globals_uri}}),
                definition('closed-global', uri, 0, 0),
                changed(uri, 2, local), definition('local', uri, 3, 0),
                changed(uri, 3, 'Процедура Общая() Далее;\n' + text), definition('no-body', uri, 1, 0),
                *END], '--globals', global_path, '--globals', another, '--globals', md)
            self.assertEqual(global_path.read_bytes(), originals)
        results = {row['id']: row['result'] for row in replies if 'result' in row}
        self.assertEqual(results['external'], location(globals_uri, 0, 10, 'Общая'))
        self.assertEqual(results['open'], location(globals_uri, 1, 10, 'Общая'))
        self.assertEqual(results['closed-global'], results['external'])
        self.assertEqual(results['local'], location(uri, 0, 10, 'Общая'))
        for key in ('private', 'ambiguous', 'binary', 'no-body'):
            self.assertIsNone(results[key], key)

    def test_references_resolve_owner_and_use_live_positions_in_md_and_ert_sources(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            form, other, text_file, options = purchase_book_sources(root)
            original = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}

            attribute = 'ДатаОприходования'
            live = ERT.replace('    Сообщить(Док.', '    Сообщить("😀"); Сообщить(Док.', 1)
            prefix = live.splitlines()[2].split(attribute.lower())[0]
            column = len(prefix.encode('utf-16-le')) // 2
            form_uri, ert_uri, other_uri = form.as_uri(), text_file.as_uri(), other.as_uri()
            replies = session([
                START, opened(ert_uri, 1, live),
                references('purchase', ert_uri, 2, column + 1, include_declaration=True),
                references('string', ert_uri, 3, 22),
                references('comment', ert_uri, 3, 44),
                references('bad-context', ert_uri, 2, column, include_declaration=None),
                opened(other_uri, 1, FORM), references('invoice', other_uri, 1, 5),
                opened(form_uri, 1, '\r\n' + FORM),
                references('unsaved', form_uri, 2, 4),
                changed(ert_uri, 2, live.replace('ЗаписьКнигиПокупок', 'СчетФактураПолученный')),
                references('reassigned', form_uri, 2, 4),
                references('invoice-reassigned', other_uri, 1, 4),
                rpc('textDocument/didClose', params={'textDocument': {'uri': ert_uri}}),
                references('closed', form_uri, 2, 4), *END,
            ], *options)
            self.assertEqual(original, {path: path.read_bytes() for path in original})

        by_id = {row['id']: row for row in replies if 'id' in row}
        self.assertTrue(by_id[1]['result']['capabilities']['referencesProvider'])
        self.assertEqual(by_id['bad-context']['error']['code'], -32602)
        ert_spot = location(ert_uri, 2, column, attribute)
        moved = location(form_uri, 2, 4, attribute)
        invoice = location(other_uri, 1, 4, attribute)
        for key, locations in {
            'purchase': [location(form_uri, 1, 4, attribute), ert_spot],
            'invoice': [invoice], 'unsaved': [moved, ert_spot], 'reassigned': [moved],
            'invoice-reassigned': [invoice, ert_spot], 'string': [], 'comment': [],
            'closed': [moved, location(ert_uri, 2, 17, attribute)],
        }.items():
            self.assertCountEqual(by_id[key]['result'], locations, key)

    def test_rename_preview_reports_replacements_and_conflicts_without_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            form, other, text_file, options = purchase_book_sources(root)
            originals = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
            uri, form_uri = text_file.as_uri(), form.as_uri()
            old, new = 'ДатаОприходования', 'ДатаПоступления'
            live = ERT.replace('    Сообщить(Док.', '    Сообщить("😀"); Сообщить(Док.', 1)
            prefix = live.splitlines()[2].split(old.lower())[0]
            column = len(prefix.encode('utf-16-le')) // 2
            with_common = live.replace('    Сообщить("Док.', '    Сообщить(Док.Комментарий);\r\n    Сообщить("Док.')
            form_live = FORM.replace('    ДатаОприходования',
                                     '    Перем ЛокальнаяДата;\r\n    ДатаОприходования')
            replies = session([
                START, opened(uri, 17, with_common), opened(form_uri, 3, form_live),
                opened(other.as_uri(), 1, FORM.replace('ДатаДок;', 'ДатаПоступления;')),
                preview_rename('ready', uri, 2, column + 1, new),
                preview_rename('duplicate', uri, 2, column, 'сУмМа'),
                preview_rename('built-in', uri, 2, column, 'НомерДок'),
                preview_rename('owner', uri, 2, column, 'ЛокальнаяДата'),
                preview_rename('form-control', uri, 2, column, 'полЕ1'),
                preview_rename('syntax', uri, 2, column, 'Теперь.Дата'),
                preview_rename('reserved', uri, 2, column, 'еСлИ'),
                preview_rename('same', uri, 2, column, old),
                preview_rename('case', uri, 2, column, old.lower()),
                preview_rename('common', uri, 3, 18, 'Примечание'),
                preview_rename('string', uri, 4, 27, new),
                preview_rename('malformed', uri, 2, column, None),
                rpc('textDocument/didClose', params={'textDocument': {'uri': uri}}),
                preview_rename('from-form', form_uri, 2, 4, new), *END,
            ], *options)
            self.assertEqual(originals, {path: path.read_bytes() for path in root.rglob('*') if path.is_file()})

        self.assertTrue(all('id' not in row for row in replies if 'method' in row))
        by_id = {row['id']: row for row in replies if 'id' in row}
        self.assertEqual(by_id[1]['result']['capabilities']['executeCommandProvider'],
                         {'commands': ['harness77.previewRename']})
        self.assertEqual(by_id['malformed']['error']['code'], -32602)
        result = by_id['ready']['result']
        self.assertEqual((result['status'], result['issues']), ('ready', []))
        self.assertEqual(result['target'], {'object_class': 'Документ', 'object_name': 'ЗаписьКнигиПокупок',
                                            'attribute': old})
        self.assertCountEqual(result['changes'], [
            {**location(uri, 2, column, old), 'oldText': old.lower(), 'newText': new, 'version': 17},
            {**location(form_uri, 2, 4, old), 'oldText': old, 'newText': new, 'version': 3},
        ])
        self.assertEqual(by_id['same']['result']['status'], 'unchanged')
        self.assertEqual(by_id['same']['result']['changes'], [])
        self.assertEqual(by_id['case']['result']['status'], 'ready')
        self.assertEqual([row['uri'] for row in by_id['case']['result']['changes']], [form_uri])
        for case, code in {'duplicate': 'attribute_exists', 'built-in': 'attribute_exists',
                           'owner': 'owner_identifier_exists', 'form-control': 'form_identifier_exists',
                           'syntax': 'invalid_name', 'reserved': 'invalid_name',
                           'common': 'shared_attribute', 'string': 'unresolved_attribute'}.items():
            blocked = by_id[case]['result']
            self.assertEqual((blocked['status'], blocked['changes']), ('blocked', []), case)
            self.assertEqual([issue['code'] for issue in blocked['issues']], [code], case)
        self.assertEqual(by_id['owner']['result']['issues'][0]['range'],
                         location(form_uri, 1, 10, 'ЛокальнаяДата')['range'])
        closed, = (row for row in by_id['from-form']['result']['changes'] if row['uri'] == uri)
        self.assertEqual((closed['version'], closed['range']), (None, location(uri, 2, 17, old)['range']))
