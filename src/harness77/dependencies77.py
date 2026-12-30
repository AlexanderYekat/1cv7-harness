"""Locate form opens, calls to global exports, and object/component dependencies in 7.7 source."""

import argparse
from collections import Counter
import json
from pathlib import Path
import struct
import sys

from . import lint77, md77
from .artifacts import _input
from .ert_module import CompoundFile, DIALOG_STREAM, MODULE_STREAM, ErtError
from .metadata77 import Metadata


def _literal(tokens):
    if len(tokens) != 1 or tokens[0].kind != 'string':
        return None
    text = tokens[0].text
    if len(text) < 2 or not text.endswith('"') or '\n' in text:
        return None
    return text[1:-1].replace('""', '"')


def _form_name(descriptor, args):
    parts = descriptor.casefold().split('.')
    if len(parts) == 2:
        cls, name = parts
        if cls in ('документ', 'обработка', 'отчет'):
            return f'{cls}.{name}.форма'
        if cls == 'элемент':
            flag = args[3] if len(args) > 3 else []
            if not flag or (len(flag) == 1 and flag[0].text == '0'):
                return f'справочник.{name}.формаэлемента'
            if len(flag) == 1 and flag[0].text == '1':
                return f'справочник.{name}.формагруппы'
    if len(parts) == 3 and parts[0] in ('справочник', 'журнал'):
        return f'{parts[0]}.{parts[1]}.формасписка.{parts[2]}'
    return None


def _configuration(path):
    path, data = _input(path)
    metadata = Metadata(data, path)
    compound = CompoundFile(data)
    modules = []
    for entry, stream, (_, owner, kind) in md77._module_entries(compound, metadata):
        text = md77._module_bytes(compound, entry, stream).decode('cp1251')
        source = lint77.Source(str(path), stream, text, is_global=stream == md77.GLOBAL)
        modules.append((source, owner or ('ГлобальныйМодуль' if source.is_global else None)))
    return metadata, modules, form_addresses(compound, metadata)


def form_addresses(compound, metadata):
    forms = {}
    for stream in lint77.cfb_paths(compound).values():
        if not stream.endswith('/' + DIALOG_STREAM):
            continue
        named = md77.module_file(stream[:-len(DIALOG_STREAM)] + MODULE_STREAM, metadata)
        if named and named[1] and named[2]:
            address = named[1] + '.' + named[2]
            key = address.casefold()
            if key in forms:
                raise ErtError(f'Неоднозначное имя формы: {address}')
            forms[key] = address
    return forms


def _component(args, shadowed):
    if len(args) != 1:
        return None
    argument = args[0]
    literal = _literal(argument)
    if literal:
        return literal
    # КаталогИБ() + "name.dll" is also a statically identifiable dependency.
    if (len(argument) == 5 and argument[0].key in ('каталогиб', 'ibdir')
            and argument[0].key not in shadowed and [t.text for t in argument[1:4]] == ['(', ')', '+']):
        suffix = _literal(argument[4:])
        if suffix:
            return 'КаталогИБ() + ' + argument[4].text
    return None


def dependency(call, args, shadowed, objects, forms):
    """Classify an unshadowed call. An unknown target stays unresolved."""
    if not args or not args[0] or call.key in shadowed:
        return None, None
    if call.key in ('загрузитьвнешнююкомпоненту', 'loadaddin'):
        return 'component', _component(args, shadowed)
    function = lint77.load_catalog().type_functions.get(call.key)
    if function == 'СоздатьОбъект':
        literal = _literal(args[0])
        return 'object', objects.get(literal.casefold()) if literal and len(args) == 1 else None
    if function in ('ОткрытьФорму', 'ОткрытьФормуМодально'):
        literal = _literal(args[0])
        return 'form', forms.get(_form_name(literal, args)) if literal else None
    return None, None


def _uses(parsed, owner, exports, global_names, objects, forms):
    source, tokens = parsed.source, parsed.tokens
    local = set() if source.is_global else set(parsed.symbols)
    shadowed = global_names | local
    functions = lint77.load_catalog().type_functions
    for begin, end, routine in lint77.scopes(parsed):
        for index in range(begin, end):
            call = tokens[index]
            if not lint77.is_unqualified_call(parsed, index) or index + 1 not in parsed.pairs:
                continue
            key = call.key
            if key in exports and key not in local:
                kind, target, position = 'export', exports[key], call
            else:
                function = functions.get(key)
                if key in shadowed or (function not in ('СоздатьОбъект', 'ОткрытьФорму', 'ОткрытьФормуМодально')
                                      and key not in ('загрузитьвнешнююкомпоненту', 'loadaddin')):
                    continue
                args = lint77.split_arguments(tokens, index + 2, parsed.pairs[index + 1])
                kind, target = dependency(call, args, shadowed, objects, forms)
                if not target:
                    continue
                position = args[0][0]
            if target:
                yield {'kind': kind, 'target': target, 'owner': owner, 'path': source.path, 'module': source.module,
                       'procedure': routine.name if routine else None, 'line': position.line,
                       'column': position.column, 'call': call.text}


def global_exports(global_module):
    declarations = [symbol for _, symbol in global_module.declarations.values()
                    if not symbol.forward] if global_module else []
    counts = Counter(symbol.token.key for symbol in declarations)
    return {s.token.key: 'ГлобальныйМодуль.' + s.name for s in declarations
            if s.exported and counts[s.token.key] == 1}


def dependencies(md, external=(), *, target=None, owner=None):
    metadata, configuration, forms = _configuration(md)
    globals_ = [lint77.parse(source) for source, _ in configuration if source.is_global]
    if len(globals_) > 1:
        raise ErtError('Неоднозначный глобальный модуль')
    global_module = globals_[0] if globals_ else None
    symbols = global_module.symbols if global_module else {}
    exports = global_exports(global_module)
    objects = {f'{cls}.{name}'.casefold(): f'{cls}.{name}'
               for cls, members in metadata.objects().items() for name in members.values()}
    modules = list(configuration)
    if external:
        for path in lint77.collect_paths(external, extensions=('.ert',)):
            if path.suffix.casefold() != '.ert':
                raise ValueError(f'Ожидается внешняя обработка ERT: {path}')
            modules.extend((source, str(path)) for source in lint77.load_sources(path))
    uses = []
    for source, caller in modules:
        if owner is not None and (caller or '').casefold() != owner.casefold():
            continue
        parsed = global_module if source.is_global and source.path == str(metadata.path) else lint77.parse(source)
        uses.extend(row for row in _uses(parsed, caller, exports, set(symbols), objects, forms)
                    if target is None or row['target'].casefold() == target.casefold())
    uses.sort(key=lambda row: (row['path'], row['module'], row['line'], row['column']))
    return {'schema_version': 1, 'tool': 'dependencies77', 'metadata': metadata.public(),
            'modules': {'configuration': len(configuration), 'external': len(modules) - len(configuration)},
            'uses': uses}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='harness77 dependencies', description=__doc__)
    parser.add_argument('md', type=Path, metavar='1Cv7.MD')
    parser.add_argument('external', nargs='*', help='Внешние ERT или каталоги с ними')
    parser.add_argument('--target', help='Ограничить карту точным именем цели')
    parser.add_argument('--owner', help='Объект вызывающего модуля или полный путь внешней ERT')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    try:
        report = dependencies(args.md, args.external, target=args.target, owner=args.owner)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as error:
        print(json.dumps({'tool': 'dependencies77', 'fatal_error': str(error)}, ensure_ascii=False)
              if args.format == 'json' else str(error), file=sys.stderr)
        return 2
    if args.format == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for row in report['uses']:
            print(f"{row['path']}::{row['module']}:{row['line']}:{row['column']}  "
                  f"{row['procedure'] or 'тело модуля'} → {row['target']} ({row['kind']})")
        print(f"Связей: {len(report['uses'])}")
    return 0
