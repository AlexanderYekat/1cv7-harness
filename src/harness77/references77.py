"""Map confirmed references to a metadata attribute in one MD snapshot and external ERTs."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
import struct
import sys

from . import lint77
from .ert_module import ErtError


def find_references(md: Path, address: str, inputs=()) -> dict:
    parts = address.split('.')
    cls = lint77.OBJECT_CLASSES.get(parts[0].casefold())
    if len(parts) != 3 or not all(parts) or cls is None:
        raise ValueError(f'Ожидается адрес Класс.Объект.Реквизит (Документ, Справочник или Регистр): {address}')
    object_key, attribute_key = (part.casefold() for part in parts[1:])
    metadata, configuration = lint77.load_configuration_sources(md)
    name = metadata.objects()[cls].get(object_key)
    attribute = metadata.attributes(cls, name).get(attribute_key) if name else None
    if attribute is None:
        raise ValueError(f'Реквизит не найден в {metadata.path.name}: {address}')

    external = []
    if inputs:
        for path in lint77.collect_paths(inputs, extensions=('.ert',)):
            if path.suffix.casefold() != '.ert':
                raise ValueError(f'Внешний исходник должен быть ERT: {path}')
            external.extend(replace(source, metadata=metadata) for source in lint77.load_sources(path))
    globals_ = [source for source in configuration if source.is_global]
    sites = set()
    lint77.analyze(configuration + external, globals_, attribute_sites={(cls, object_key, attribute_key): sites})
    return {
        'schema_version': 1, 'tool': 'references77', 'scope': 'confirmed_attribute_references',
        'metadata': metadata.public(),
        'target': {'object_class': cls, 'object_name': name, 'attribute': attribute.name},
        'modules': {'configuration': len(configuration), 'external': len(external)},
        'uses': [asdict(site) for site in sorted(sites)],
    }


def _text(report):
    target = report['target']
    address = f"{target['object_class']}.{target['object_name']}.{target['attribute']}"
    yield f"{address} — подтверждённых обращений: {len(report['uses'])}."
    for use in report['uses']:
        routine = use['procedure'] or 'тело модуля'
        yield (f"  {use['path']}::{use['module']}:{use['line']}:{use['column']}  "
               f"{routine} — {use['expression']}")
    counts = report['modules']
    yield f"Проверено модулей в MD: {counts['configuration']}. Внешних модулей: {counts['external']}."


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='harness77 references', description=__doc__)
    parser.add_argument('md', type=Path, metavar='1Cv7.MD', help='Снимок конфигурации')
    parser.add_argument('attribute', metavar='КЛАСС.ОБЪЕКТ.РЕКВИЗИТ')
    parser.add_argument('external', nargs='*', metavar='ERT', help='Внешние ERT или каталоги с ними')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    try:
        report = find_references(args.md, args.attribute, args.external)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        error = {'schema_version': 1, 'tool': 'references77', 'fatal_error': str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == 'json' else f'references77: {exc}',
              file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == 'json' else '\n'.join(_text(report)))
    return 0
