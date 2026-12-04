"""Compare two 1Cv7.MD snapshots and locate external code affected by removed attributes."""

import argparse
from dataclasses import asdict, replace
import json
from pathlib import Path
import struct
import sys

from . import lint77
from .ert_module import ErtError
from .metadata77 import Metadata
from .suite77 import load_suite


def _snapshot(path: Path):
    path = path.resolve()
    if path.suffix.casefold() != '.md':
        raise ValueError(f'Ожидается файл метаданных 1Cv7.MD: {path}')
    # The schema and global declarations must come from the same bytes.
    data = path.read_bytes()
    metadata = lint77.base_metadata(Metadata(data, path))
    return metadata, lint77.global_module(path, data=data)


def _removed_attributes(before, after):
    removed = {}
    for cls in sorted(lint77.ATTRIBUTE_CLASSES):
        old_objects = before.objects()[cls]
        new_objects = after.objects()[cls]
        for obj in sorted(old_objects.keys() & new_objects.keys()):
            old = before.attributes(cls, obj)
            new = after.attributes(cls, obj)
            for member in sorted(old.keys() - new.keys()):
                removed[cls, obj, member] = {
                    'kind': 'attribute_removed', 'object_class': cls,
                    'object_name': old_objects[obj], 'attribute': old[member].name,
                }
    return removed


def _sites(sources, metadata, global_module, removed):
    sites = {key: set() for key in removed}
    if sites:
        modules = [replace(source, metadata=metadata) for source in sources]
        lint77.analyze(modules, [global_module] if global_module else [], attribute_sites=sites)
    return sites


def _scenario_selection(suite, affected):
    paths = sorted({Path(path) for path, module in affected}, key=str)
    matches = {path: [] for path in paths}
    for scenario in suite.scenarios:
        for source in set(scenario.sources).intersection(matches):
            matches[source].append({'id': scenario.scenario_id, 'project': str(scenario.project)})
    return {'suite': str(suite.path), 'files': [
        {'path': str(path), 'scenarios': matches[path]} for path in paths
    ]}


def compare(before: Path, after: Path, inputs, *, suite: Path | None = None) -> dict:
    profile = load_suite(suite) if suite is not None else None
    old_md, old_global = _snapshot(before)
    new_md, new_global = _snapshot(after)
    sources = []
    for path in lint77.collect_paths(inputs):
        if path.suffix.casefold() == '.md':
            raise ValueError(f'Для сравнения укажите MD через --before и --after. '
                             f'В качестве исходников принимаются внешние обработки и текст: {path}')
        sources.extend(lint77.load_sources(path))

    removed = _removed_attributes(old_md, new_md)
    old_sites = _sites(sources, old_md, old_global, removed)
    new_sites = _sites(sources, new_md, new_global, removed)
    changes, affected = [], set()
    for key, change in removed.items():
        # An expression must bind to the same object in both configurations.
        sites = sorted(old_sites[key] & new_sites[key])
        affected.update((site.path, site.module) for site in sites)
        changes.append({**change, 'uses': [asdict(site) for site in sites]})
    report = {
        'schema_version': 1, 'tool': 'impact77', 'scope': 'removed_attributes_in_external_modules',
        'before': old_md.public(), 'after': new_md.public(), 'modules': len(sources),
        'affected_modules': len(affected), 'changes': changes,
    }
    if profile is not None:
        report['scenario_selection'] = _scenario_selection(profile, affected)
    return report


def _text(report):
    for label, snapshot in [('До', report['before']), ('После', report['after'])]:
        yield f"{label}: {snapshot['path']} (SHA-256 {snapshot['sha256'][:12]})"
    for change in report['changes']:
        target = f"{change['object_class']}.{change['object_name']}.{change['attribute']}"
        yield f"Исчез реквизит {target}. Подтверждённых мест использования: {len(change['uses'])}."
        for use in change['uses']:
            module = '::' + use['module'] if use['module'] else ''
            routine = use['procedure'] or 'тело модуля'
            yield (f"  {use['path']}{module}:{use['line']}:{use['column']}  "
                   f"{routine} — {use['expression']}")
    if 'scenario_selection' in report:
        for file in report['scenario_selection']['files']:
            if file['scenarios']:
                for scenario in file['scenarios']:
                    yield f"  {file['path']} — сценарий «{scenario['id']}» ({scenario['project']})"
            else:
                yield f"  {file['path']} — сценарий не задан."
    yield (f"Проверено внешних модулей: {report['modules']}. Исчезнувших реквизитов: "
           f"{len(report['changes'])}. Затронуто модулей: {report['affected_modules']}.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='harness77 impact', description=(
        'Ищет в переданных модулях обращения к реквизитам, исчезнувшим между двумя версиями 1Cv7.MD.'))
    parser.add_argument('--before', type=Path, required=True, metavar='MD', help='Исходная конфигурация')
    parser.add_argument('--after', type=Path, required=True, metavar='MD', help='Новая конфигурация')
    parser.add_argument('--suite', type=Path, metavar='TOML',
                        help='Подобрать сценарии для затронутых файлов по связям sources из манифеста suite')
    parser.add_argument('paths', nargs='+', help='Внешние ERT, текстовые модули или каталоги исходников')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    try:
        report = compare(args.before, args.after, args.paths, suite=args.suite)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        error = {'schema_version': 1, 'tool': 'impact77', 'fatal_error': str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == 'json' else f'impact77: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == 'json' else '\n'.join(_text(report)))
    return int(report['affected_modules'] > 0)
