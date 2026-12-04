"""Diagnostics and routine navigation for unsaved text documents over LSP stdio."""

import argparse
from dataclasses import dataclass
from functools import cached_property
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


def _utf16_width(text):
    return len(text.encode('utf-16-le', 'surrogatepass')) // 2


def _range(lines, line, column, length):
    line -= 1
    text = lines[line]
    index = column - 1
    # lint counts Unicode code points; LSP uses UTF-16 code units by default.
    start = _utf16_width(text[:index])
    width = _utf16_width(text[index:index + length])
    return {'start': {'line': line, 'character': start},
            'end': {'line': line, 'character': start + width}}


def _diagnostic(row, lines):
    return {'range': _range(lines, row['line'], row['column'], 1),
            'severity': 1 if row['severity'] == 'error' else 2,
            'code': row['rule'], 'message': row['message'], 'source': 'lint77'}


@dataclass
class Module:
    uri: str | None
    source: lint77.Source

    @cached_property
    def lines(self):
        return self.source.text.replace('\r\n', '\n').replace('\r', '\n').split('\n')

    @cached_property
    def parsed(self):
        return lint77.parse(self.source)

    def routine_at(self, line, character):
        if line >= len(self.lines):
            return None
        text = self.lines[line]
        offset = 0
        for column, char in enumerate(text, 1):
            if offset == character:
                break
            offset += 1 if ord(char) <= 0xffff else 2
            if offset > character:
                return None
        else:
            return None
        for index, token in enumerate(self.parsed.tokens):
            if token.line > line + 1 or (token.line == line + 1 and token.column > column):
                break
            if token.kind != 'id' or token.line != line + 1 or column >= token.column + len(token.text):
                continue
            declaration = self.parsed.declarations.get(index - 1)
            if (declaration and declaration[1].token is token) or lint77.is_unqualified_call(self.parsed, index):
                return token.key
            return None
        return None

    def implementations(self, name, *, exported=False):
        for _, symbol in self.parsed.declarations.values():
            if symbol.token.key == name and not symbol.forward and (not exported or symbol.exported):
                yield self, symbol.token


class Server:
    def __init__(self, output, args):
        self.output = output
        self.state = 'new'
        self.documents: dict[str, tuple[int, Module]] = {}
        self.dialog = lint77.dialog_context(args.dialog) if args.dialog else None
        self.metadata = lint77.load_metadata(args.metadata) if args.metadata else None
        paths = dict.fromkeys(Path(name).resolve() for name in args.globals)
        self.global_modules = [
            Module(None if source.module else Path(source.path).as_uri(), source)
            for path in paths for source in lint77.load_global_sources(path)
        ]
        self.allow = args.allow
        self.strict = args.strict

    def send(self, **message):
        body = json.dumps({'jsonrpc': '2.0', **message}).encode('utf-8')
        self.output.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
        self.output.flush()

    def error(self, request_id, code, message):
        self.send(id=request_id, error={'code': code, 'message': message})

    def request(self, method, request_id, params):
        if method == 'initialize' and self.state == 'new':
            self.state = 'running'
            self.send(id=request_id, result={
                'capabilities': {'positionEncoding': 'utf-16', 'textDocumentSync': {'openClose': True, 'change': 1},
                                 'definitionProvider': True},
                'serverInfo': {'name': 'harness77', 'version': __version__}})
        elif self.state == 'new':
            self.error(request_id, -32002, 'Server not initialized')
        elif self.state == 'shutdown' or method == 'initialize':
            self.error(request_id, -32600, 'Invalid request for current server state')
        elif method == 'shutdown':
            self.state = 'shutdown'
            self.send(id=request_id, result=None)
        elif method == 'textDocument/definition':
            try:
                uri = params['textDocument']['uri']
                line, character = params['position']['line'], params['position']['character']
                if (not isinstance(uri, str) or not uri or type(line) is not int or line < 0
                        or type(character) is not int or character < 0):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                self.error(request_id, -32602, 'Expected a document URI and a non-negative position')
                return
            self.send(id=request_id, result=self.definition(uri, line, character))
        else:
            self.error(request_id, -32601, 'Method not found')

    def definition(self, uri, line, character):
        opened = self.documents.get(uri)
        if opened is None:
            return None
        _, module = opened
        name = module.routine_at(line, character)
        if name is None:
            return None
        if name in module.parsed.symbols:
            targets = list(module.implementations(name))
        else:
            # Only declared global modules contribute exports. Prefer their live buffers when open.
            buffers = {Path(item.source.path): item for uri, (_, item) in self.documents.items()
                       if urlsplit(uri).scheme == 'file'}
            targets = []
            for global_module in self.global_modules:
                target = (buffers.get(Path(global_module.source.path), global_module)
                          if global_module.uri else global_module)
                targets.extend(target.implementations(name, exported=True))
        if len(targets) != 1:
            return None
        target, token = targets[0]
        if target.uri is None:
            return None
        return {'uri': target.uri, 'range': _range(target.lines, token.line, token.column, len(token.text))}

    def diagnostics(self, module):
        source = module.source
        path = source.path
        globals_ = [source if g.uri and Path(g.source.path) == Path(path) else g.source
                    for g in self.global_modules]
        report = lint77.analyze([source], globals_, self.allow, self.strict)
        return [_diagnostic(row, module.lines) for row in report['diagnostics']
                if row['path'] == path and not row['module']]

    def document(self, method, params):
        doc = params['textDocument']
        uri = doc['uri']
        if not isinstance(uri, str) or not uri:
            raise ValueError('Expected a document URI')
        if method == 'textDocument/didClose':
            if self.documents.pop(uri, None) is not None:
                self.send(method='textDocument/publishDiagnostics', params={'uri': uri, 'diagnostics': []})
            return
        version = doc['version']
        if type(version) is not int:
            raise ValueError('Expected an integer document version')
        if method == 'textDocument/didOpen':
            text = doc['text']
        else:
            if uri not in self.documents or version <= self.documents[uri][0]:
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
        source = lint77.Source(_source_path(uri), '', text, dialog=self.dialog, metadata=self.metadata)
        module = Module(uri, source)
        self.documents[uri] = (version, module)
        try:
            diagnostics = self.diagnostics(module)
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
                    self.request(method, request_id, message.get('params'))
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
