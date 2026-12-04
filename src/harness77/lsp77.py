"""Push lint77 diagnostics for unsaved text documents over LSP stdio."""

import argparse
import json
from pathlib import Path
import struct
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import __version__, lint77
from .ert_module import ErtError


def _read_frame(stream):
    length = None
    remaining = 8192
    while True:
        line = stream.readline(remaining + 1)
        if not line and remaining == 8192:
            return None
        remaining -= len(line)
        if remaining < 0 or not line.endswith(b'\r\n'):
            raise ValueError('Invalid or incomplete LSP header')
        if line == b'\r\n':
            break
        key, separator, value = line[:-2].partition(b':')
        if not separator:
            raise ValueError('Invalid LSP header')
        if key.lower() == b'content-length':
            if length is not None or not value.strip().isdigit():
                raise ValueError('Invalid Content-Length')
            length = int(value)
    if length is None or length > 32 * 1024 * 1024:
        raise ValueError('Missing Content-Length or LSP message exceeds 32 MiB')
    body = stream.read(length)
    if len(body) != length:
        raise ValueError('Incomplete LSP message')
    return body


def _source_path(uri):
    parts = urlsplit(uri)
    if parts.scheme != 'file':
        return uri
    host = '//' + parts.netloc if parts.netloc and parts.netloc.lower() != 'localhost' else ''
    return str(Path(url2pathname(host + parts.path)))


def _diagnostic(row, lines):
    line = row['line'] - 1
    text = lines[line]
    index = row['column'] - 1
    # lint counts Unicode code points; LSP uses UTF-16 code units by default.
    start = len(text[:index].encode('utf-16-le', 'surrogatepass')) // 2
    width = len(text[index:index + 1].encode('utf-16-le', 'surrogatepass')) // 2
    return {'range': {'start': {'line': line, 'character': start},
                      'end': {'line': line, 'character': start + width}},
            'severity': 1 if row['severity'] == 'error' else 2,
            'code': row['rule'], 'message': row['message'], 'source': 'lint77'}


class Server:
    def __init__(self, output, args):
        self.output = output
        self.state = 'new'
        self.versions = {}
        self.dialog = lint77.dialog_context(args.dialog) if args.dialog else None
        self.metadata = lint77.load_metadata(args.metadata) if args.metadata else None
        paths = dict.fromkeys(Path(name).resolve() for name in args.globals)
        self.globals = [source for path in paths for source in lint77.load_global_sources(path)]
        self.allow = args.allow
        self.strict = args.strict

    def send(self, **message):
        body = json.dumps({'jsonrpc': '2.0', **message}).encode('utf-8')
        self.output.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
        self.output.flush()

    def error(self, request_id, code, message):
        self.send(id=request_id, error={'code': code, 'message': message})

    def request(self, method, request_id):
        if method == 'initialize' and self.state == 'new':
            self.state = 'running'
            self.send(id=request_id, result={
                'capabilities': {'positionEncoding': 'utf-16', 'textDocumentSync': {'openClose': True, 'change': 1}},
                'serverInfo': {'name': 'harness77', 'version': __version__}})
        elif self.state == 'new':
            self.error(request_id, -32002, 'Server not initialized')
        elif self.state == 'shutdown' or method == 'initialize':
            self.error(request_id, -32600, 'Invalid request for current server state')
        elif method == 'shutdown':
            self.state = 'shutdown'
            self.send(id=request_id, result=None)
        else:
            self.error(request_id, -32601, 'Method not found')

    def diagnostics(self, uri, text):
        path = _source_path(uri)
        source = lint77.Source(path, '', text, dialog=self.dialog, metadata=self.metadata)
        globals_ = [source if not g.module and Path(g.path) == Path(path) else g for g in self.globals]
        report = lint77.analyze([source], globals_, self.allow, self.strict)
        lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
        return [_diagnostic(row, lines) for row in report['diagnostics']
                if row['path'] == path and not row['module']]

    def document(self, method, params):
        doc = params['textDocument']
        uri = doc['uri']
        if not isinstance(uri, str) or not uri:
            raise ValueError('Expected a document URI')
        if method == 'textDocument/didClose':
            if self.versions.pop(uri, None) is not None:
                self.send(method='textDocument/publishDiagnostics', params={'uri': uri, 'diagnostics': []})
            return
        version = doc['version']
        if type(version) is not int:
            raise ValueError('Expected an integer document version')
        if method == 'textDocument/didOpen':
            text = doc['text']
        else:
            if uri not in self.versions or version <= self.versions[uri]:
                return
            changes = params['contentChanges']
            if not isinstance(changes, list) or not changes:
                raise ValueError('Expected a full text change')
            for change in changes:
                if not isinstance(change, dict) or 'range' in change or not isinstance(change.get('text'), str):
                    raise ValueError('Expected a full text change')
            text = changes[-1]['text']
        if not isinstance(text, str):
            raise ValueError('Expected document text')
        self.versions[uri] = version
        try:
            diagnostics = self.diagnostics(uri, text)
        except (ValueError, OSError, ErtError, RecursionError) as exc:
            # Replace the previous version's findings and allow the next edit to recover.
            position = {'line': 0, 'character': 0}
            diagnostics = [{'range': {'start': position, 'end': position}, 'severity': 1,
                            'source': 'harness77', 'message': f'Не удалось проверить модуль: {exc}'}]
        self.send(method='textDocument/publishDiagnostics',
                  params={'uri': uri, 'version': version, 'diagnostics': diagnostics})

    def serve(self, stream):
        while (body := _read_frame(stream)) is not None:
            try:
                message = json.loads(body.decode('utf-8'))
            except (ValueError, RecursionError):
                self.error(None, -32700, 'Parse error')
                continue
            if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
                    or not isinstance(message.get('method'), str)):
                self.error(None, -32600, 'Invalid Request')
                continue
            method = message['method']
            if 'id' in message:
                request_id = message['id']
                if type(request_id) not in (int, str):
                    self.error(None, -32600, 'Invalid request id')
                else:
                    self.request(method, request_id)
            elif method == 'exit':
                break
            elif self.state == 'running' and method in (
                    'textDocument/didOpen', 'textDocument/didChange', 'textDocument/didClose'):
                try:
                    self.document(method, message.get('params', {}))
                except (KeyError, TypeError, ValueError, OSError, ErtError, RecursionError) as exc:
                    self.send(method='window/logMessage', params={'type': 1, 'message': f'{method}: {exc}'})
        return 0 if self.state == 'shutdown' else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog='harness77 lsp', description=__doc__)
    lint77.add_context_arguments(parser)
    args = parser.parse_args(argv)
    try:
        return Server(sys.stdout.buffer, args).serve(sys.stdin.buffer)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        print(f'harness77 lsp: {exc}', file=sys.stderr)
        return 2
