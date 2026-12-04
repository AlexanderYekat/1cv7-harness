"""Diagnostics and source navigation for text documents over LSP stdio."""

import argparse
from dataclasses import dataclass, replace
from functools import cached_property
import json
from pathlib import Path
import re
import struct
import sys
from urllib.parse import urlsplit
from urllib.request import url2pathname

from . import __version__, lint77
from .ert_module import ErtError
from .metadata77 import GENERAL


PREVIEW_RENAME = 'harness77.previewRename'
ATTRIBUTE_NAME = re.compile(r'[A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*')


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


def _position_params(params):
    try:
        uri = params['textDocument']['uri']
        line, character = params['position']['line'], params['position']['character']
        if (isinstance(uri, str) and uri and type(line) is int and type(character) is int
                and min(line, character) >= 0):
            return uri, line, character
    except (KeyError, TypeError):
        pass
    raise ValueError('Expected a document URI and a non-negative position')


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


def _md_text_sources(root, metadata, sources):
    from .md77 import module_file

    root = root.resolve()
    if not root.is_dir():
        raise ValueError(f'Каталог исходников MD не найден: {root}')
    for source in sources:
        named = module_file(source.module, metadata)
        if named is None:
            continue
        path = (root / named[0]).resolve()
        if not path.is_relative_to(root):
            raise ValueError(f'Модуль находится вне каталога исходников MD: {path}')
        yield path, source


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

    def token_at(self, line, character):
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
            if token.kind == 'id' and token.line == line + 1 and column < token.column + len(token.text):
                return index, token
        return None

    def routine_at(self, line, character):
        match = self.token_at(line, character)
        if match is None:
            return None
        index, token = match
        declaration = self.parsed.declarations.get(index - 1)
        if (declaration and declaration[1].token is token) or lint77.is_unqualified_call(self.parsed, index):
            return token.key
        return None

    def implementations(self, name, *, exported=False):
        for _, symbol in self.parsed.declarations.values():
            if symbol.token.key == name and not symbol.forward and (not exported or symbol.exported):
                yield self, symbol.token

    def location(self, line, column, length):
        return {'uri': self.uri, 'range': _range(self.lines, line, column, length)}


@dataclass
class AttributeReferences:
    key: tuple[str, str, str]
    modules: dict[str, Module]
    sites: list[lint77.AttributeSite]

    def location(self, site):
        return self.modules[site.path].location(site.line, site.column, len(site.expression.rsplit('.', 1)[-1]))


class Server:
    def __init__(self, output, args):
        self.output = output
        self.state = 'new'
        self.documents: dict[str, tuple[int, Module]] = {}
        self.dialog = lint77.dialog_context(args.dialog) if args.dialog else None
        self.text_sources: dict[Path, lint77.Source] = {}
        self.md_global = None
        if args.md_sources:
            self.metadata, configuration = lint77.load_configuration_sources(args.metadata)
            for path, source in _md_text_sources(args.md_sources, self.metadata, configuration):
                self.add_text_source(path, source)
                if source.is_global:
                    self.md_global = self.text_sources[path]
        else:
            self.metadata = lint77.load_metadata(args.metadata) if args.metadata else None
        for ert, text in args.ert_source:
            if ert.suffix.casefold() != '.ert':
                raise ValueError(f'Ожидается внешняя обработка ERT: {ert}')
            sources = lint77.load_sources(ert)
            if len(sources) != 1:
                raise ValueError(f'Для --ert-source нужен один модуль в {ert}')
            self.add_text_source(text.resolve(), sources[0])
        paths = dict.fromkeys(Path(name).resolve() for name in args.globals)
        self.global_modules = [
            Module(None if source.module else Path(source.path).as_uri(), source)
            for path in paths for source in lint77.load_global_sources(path)
        ]
        self.allow = args.allow
        self.strict = args.strict

    def add_text_source(self, path, source):
        if path in self.text_sources or path.suffix.casefold() not in ('.1s', '.bsl', '.txt'):
            raise ValueError(f'Ожидается отдельный текстовый файл .1s, .bsl или .txt для каждого модуля: {path}')
        self.text_sources[path] = replace(source, path=str(path), module='', text='', metadata=self.metadata)

    def send(self, **message):
        body = json.dumps({'jsonrpc': '2.0', **message}).encode('utf-8')
        self.output.write(f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii') + body)
        self.output.flush()

    def error(self, request_id, code, message):
        self.send(id=request_id, error={'code': code, 'message': message})

    def request(self, method, request_id, params):
        if method == 'initialize' and self.state == 'new':
            self.state = 'running'
            capabilities = {'positionEncoding': 'utf-16', 'textDocumentSync': {'openClose': True, 'change': 1},
                            'definitionProvider': True, 'referencesProvider': self.metadata is not None}
            if self.metadata is not None:
                capabilities['executeCommandProvider'] = {'commands': [PREVIEW_RENAME]}
            self.send(id=request_id, result={
                'capabilities': capabilities,
                'serverInfo': {'name': 'harness77', 'version': __version__}})
        elif self.state == 'new':
            self.error(request_id, -32002, 'Server not initialized')
        elif self.state == 'shutdown' or method == 'initialize':
            self.error(request_id, -32600, 'Invalid request for current server state')
        elif method == 'shutdown':
            self.state = 'shutdown'
            self.send(id=request_id, result=None)
        elif method == 'workspace/executeCommand':
            self.execute_command(request_id, params)
        elif method in ('textDocument/definition', 'textDocument/references'):
            try:
                uri, line, character = _position_params(params)
            except ValueError as exc:
                self.error(request_id, -32602, str(exc))
                return
            if method == 'textDocument/definition':
                self.send(id=request_id, result=self.definition(uri, line, character))
                return
            context = params.get('context')
            if not isinstance(context, dict) or type(context.get('includeDeclaration')) is not bool:
                self.error(request_id, -32602, 'Expected a reference context with includeDeclaration')
                return
            try:
                self.send(id=request_id, result=self.references(uri, line, character))
            except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
                self.error(request_id, -32603, f'Не удалось найти ссылки: {exc}')
        else:
            self.error(request_id, -32601, 'Method not found')

    def execute_command(self, request_id, params):
        try:
            if not isinstance(params, dict) or params.get('command') != PREVIEW_RENAME:
                raise ValueError('Unknown workspace command')
            args = params.get('arguments')
            if not isinstance(args, list) or len(args) != 1 or not isinstance(args[0], dict):
                raise ValueError('Expected a single rename preview argument')
            uri, line, character = _position_params(args[0])
            new_name = args[0].get('newName')
            if not isinstance(new_name, str):
                raise ValueError('Expected a string newName')
        except ValueError as exc:
            self.error(request_id, -32602, str(exc))
            return
        try:
            self.send(id=request_id, result=self.preview_rename(uri, line, character, new_name))
        except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
            self.error(request_id, -32603, f'Не удалось подготовить переименование: {exc}')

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
        return target.location(token.line, token.column, len(token.text))

    def references(self, uri, line, character):
        result = self.attribute_references(uri, line, character)
        return [result.location(site) for site in result.sites] if result else []

    def attribute_references(self, uri, line, character):
        opened = self.documents.get(uri)
        if opened is None or self.metadata is None:
            return None
        _, module = opened
        match = module.token_at(line, character)
        if match is None:
            return None
        _, token = match
        name = token.key
        objects = self.metadata.objects()
        candidates = {(cls, key, name): set()
                      for cls in lint77.OBJECT_CLASSES.values() for key in objects[cls]
                      if name in (self.metadata.attributes(cls, key) or {})}
        if not candidates:
            return None

        buffers = {Path(item.source.path).resolve(): item for _, item in self.documents.values()
                   if urlsplit(item.uri).scheme == 'file'}
        globals_ = [buffers.get(Path(item.source.path), item) if item.uri else item
                    for item in self.global_modules]
        if not globals_ and self.md_global is not None:
            global_module = self.text_module(self.md_global, buffers)
            if global_module is not None:
                globals_.append(global_module)
        global_sources = [replace(item.source, metadata=self.metadata) for item in globals_]
        lint77.analyze([module.source], global_sources, self.allow, attribute_sites=candidates)
        targets = [key for key, uses in candidates.items() if any(
            (site.line, site.column) == (token.line, token.column) for site in uses)]
        if len(targets) != 1:
            return None

        by_path = {item.source.path: item for _, item in self.documents.values()}
        for item in globals_:
            if item.uri:
                by_path.setdefault(item.source.path, item)
        for source in self.text_sources.values():
            if source.path in by_path:
                continue
            item = self.text_module(source, buffers)
            if item is not None:
                by_path.setdefault(item.source.path, item)
        sites = set()
        # A use must spell the member in the source. Keep global context for the matching modules.
        sources = [replace(item.source, metadata=self.metadata) for item in by_path.values()
                   if item.source.is_global or name in item.source.text.casefold()]
        lint77.analyze(sources, global_sources, self.allow, attribute_sites={targets[0]: sites})
        return AttributeReferences(targets[0], by_path, sorted(sites))

    def preview_rename(self, uri, line, character, new_name):
        report = {'status': 'blocked', 'target': None, 'newName': new_name, 'changes': [], 'issues': []}
        result = self.attribute_references(uri, line, character)
        if result is None:
            report['issues'].append({'code': 'unresolved_attribute',
                                     'message': 'Поставьте курсор на обращение к реквизиту с известным владельцем.'})
            return report
        cls, kind, name = result.key
        attributes = self.metadata.attributes(cls, kind)
        attribute = attributes[name]
        report['target'] = {'object_class': cls, 'object_name': self.metadata.objects()[cls][kind],
                            'attribute': attribute.name}
        new_key = new_name.casefold()
        catalog = lint77.load_catalog()
        if new_name == attribute.name:
            report['status'] = 'unchanged'
        elif not ATTRIBUTE_NAME.fullmatch(new_name) or new_key in lint77.KEYWORDS or new_key in catalog.reserved:
            report['issues'].append({'code': 'invalid_name', 'message': f'{new_name!r} не подходит как имя реквизита 1С 7.7.'})
        elif attribute.part == GENERAL:
            report['issues'].append({'code': 'shared_attribute',
                                     'message': 'Общий реквизит требует проверки всех видов документов.'})
        elif new_key != name and (new_key in attributes or new_key in catalog.object_attributes[cls]):
            report['issues'].append({'code': 'attribute_exists', 'message': f'У объекта уже есть реквизит {new_name!r}.'})
        else:
            if new_key != name:
                report['issues'] = list(self.rename_scope_conflicts(result, new_name))
            if not report['issues']:
                report['status'] = 'ready'
                for site in result.sites:
                    old_text = site.expression.rsplit('.', 1)[-1]
                    if old_text != new_name:
                        location = result.location(site)
                        version, _ = self.documents.get(location['uri'], (None, None))
                        report['changes'].append({**location, 'version': version, 'oldText': old_text, 'newText': new_name})
        return report

    @staticmethod
    def rename_scope_conflicts(result, new_name):
        cls, kind, _ = result.key
        new_key = new_name.casefold()
        for module in result.modules.values():
            owner = module.source.owner
            if owner is None or (owner[0], owner[1].casefold()) != (cls, kind):
                continue
            if new_key in (module.source.dialog or ()):
                yield {'code': 'form_identifier_exists', 'uri': module.uri,
                       'message': f'В форме владельца уже есть идентификатор {new_name!r}.'}
            if new_key not in module.source.text.casefold():
                continue
            tokens = module.parsed.tokens
            for i, token in enumerate(tokens):
                if token.kind == 'id' and token.key == new_key and (i == 0 or tokens[i-1].text not in ('.', '~')):
                    yield {'code': 'owner_identifier_exists', **module.location(token.line, token.column, len(token.text)),
                           'message': f'Имя {token.text!r} уже используется в модуле владельца.'}

    @staticmethod
    def text_module(source, buffers):
        path = Path(source.path)
        if path in buffers:
            return buffers[path]
        try:
            loaded, = lint77.load_sources(path)
        except FileNotFoundError:
            return None
        return Module(path.as_uri(), replace(source, text=loaded.text))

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
        path = _source_path(uri)
        configured = None
        if self.text_sources and urlsplit(uri).scheme == 'file':
            configured = self.text_sources.get(Path(path).resolve())
        source = (replace(configured, path=path, text=text) if configured else
                  lint77.Source(path, '', text, dialog=self.dialog, metadata=self.metadata))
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
    parser.add_argument('--md-sources', type=Path, metavar='DIR', help='Каталог исходников в раскладке md-extract')
    parser.add_argument('--ert-source', type=Path, action='append', nargs=2, default=[], metavar=('ERT', 'TEXT'),
                        help='Внешняя обработка и её текстовый модуль. Можно повторять.')
    args = parser.parse_args(argv)
    if (args.md_sources or args.ert_source) and args.metadata is None:
        parser.error('--md-sources и --ert-source требуют --metadata')
    try:
        return Server(sys.stdout.buffer, args).serve(sys.stdin.buffer)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        print(f'harness77 lsp: {exc}', file=sys.stderr)
        return 2
