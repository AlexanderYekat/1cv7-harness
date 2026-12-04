"""Exercise the stdio entry point with the same document and context as lint."""

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77.ert_module import encode_dialog
from test_ert_dialog import DIALOG, make_ert
from test_lint77_attributes import ATTRIBUTE_TEXT
from test_metadata77 import make_md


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
