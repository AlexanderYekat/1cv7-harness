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
from .report77 import sha256_bytes, sha256_file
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


def _platform_result(report_path, run):
    from .history77 import hash_value, mapping

    path = report_path.parent / 'platform-result.json'
    recorded = mapping(run.get('platform_protocol'))
    if not path.is_file():
        if recorded.get('exists'):
            raise ValueError(f'Не найден сохранённый протокол платформы: {path}')
        return None
    if path.resolve().parent != report_path.parent:
        raise ValueError(f'Протокол платформы находится вне каталога прогона: {path}')
    raw = path.read_bytes()
    digest = sha256_bytes(raw)
    if recorded and (recorded.get('complete') is not True or recorded.get('sha256') != digest
                     or recorded.get('size_bytes') != len(raw) or recorded.get('path') != path.name):
        raise ValueError(f'Сохранённый протокол платформы изменился: {path}')
    result = mapping(json.loads(raw))
    ert_hash = hash_value(mapping(run.get('artifact')).get('sha256'))
    if (result.get('platform_checked') is not True or result.get('run_id') != run['run_id']
            or not ert_hash or result.get('ert_sha256') != ert_hash):
        raise ValueError(f'Протокол платформы относится к другому прогону или ERT: {path}')
    return {'path': str(path), 'sha256': digest, 'recorded_hash_verified': bool(recorded)}


def _attach_results(selection, profile, path, after_hash):
    from .config77 import path_tag
    from .history77 import hash_value, linked_run, mapping, read_report

    path = path.resolve(strict=True)
    saved = read_report(path, 'suite')
    if (not saved['complete'] or saved['name'] != profile.suite_id
            or mapping(saved.get('inputs')).get('sha256') != sha256_file(profile.path)):
        raise ValueError(f'Ожидается завершённый отчёт для текущего манифеста: {path}')
    rows = {row['id']: row for row in saved['scenarios']}
    used = {scenario['id'] for file in selection['files'] for scenario in file['scenarios']}
    results = []
    for scenario in profile.scenarios:
        if scenario.scenario_id not in used:
            continue
        row = rows.get(scenario.scenario_id)
        result = {'id': scenario.scenario_id, 'status': row['status'] if row else 'not_run',
                  'run': None, 'platform_checked': False, 'tested_md_sha256': None,
                  'after_tested': None, 'protocol': None}
        results.append(result)
        if row is None:
            continue
        if row.get('project') != path_tag(scenario.project):
            raise ValueError(f"Сценарий {scenario.scenario_id}: другой профиль проекта в отчёте")
        run_path, run = linked_run(path, row)
        if run is None:
            if row['status'] in ('passed', 'failed'):
                raise ValueError(f"У выполненного сценария нет отчёта: {scenario.scenario_id}")
            continue
        result.update(run=str(run_path), run_id=run['run_id'], run_sha256=row['report']['sha256'],
                      platform_checked=run.get('platform_checked') is True)
        stage = next((s for s in run['stages'] if s['stage'] == 'platform_check'), {})
        if result['platform_checked'] and mapping(run.get('platform')).get('backend') == 'native':
            # The copy records the actual installed configuration. A stand pin describes its source.
            digest = hash_value(mapping(stage.get('base_copy')).get('md_sha256'))
            result['tested_md_sha256'] = digest
            result['after_tested'] = digest == after_hash if digest else None
            result['protocol'] = _platform_result(run_path, run)
    selection['execution'] = {'suite_report': str(path), 'suite_id': saved['suite_id'], 'scenarios': results}


def compare(before: Path, after: Path, inputs, *, suite: Path | None = None, suite_report: Path | None = None) -> dict:
    if suite_report is not None and suite is None:
        raise ValueError('--suite-report требует --suite')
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
        if suite_report is not None:
            _attach_results(report['scenario_selection'], profile, suite_report, new_md.sha256)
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
        for row in report['scenario_selection'].get('execution', {}).get('scenarios', []):
            snapshot = {True: 'версия после изменения', False: 'другой снимок', None: 'снимок не подтверждён'}
            yield f"  {row['id']} — {row['status']}, {snapshot[row['after_tested']]}{', ' + row['run'] if row['run'] else ''}"
            if row['protocol']:
                yield f"    Протокол платформы: {row['protocol']['path']}"
    yield (f"Проверено внешних модулей: {report['modules']}. Исчезнувших реквизитов: "
           f"{len(report['changes'])}. Затронуто модулей: {report['affected_modules']}.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog='harness77 impact', description=(
        'Ищет в переданных модулях обращения к реквизитам, исчезнувшим между двумя версиями 1Cv7.MD.'))
    parser.add_argument('--before', type=Path, required=True, metavar='MD', help='Исходная конфигурация')
    parser.add_argument('--after', type=Path, required=True, metavar='MD', help='Новая конфигурация')
    parser.add_argument('--suite', type=Path, metavar='TOML',
                        help='Подобрать сценарии для затронутых файлов по связям sources из манифеста suite')
    parser.add_argument('--suite-report', type=Path, metavar='suite.json',
                        help='Приложить сохранённые результаты этих сценариев и протокол платформы')
    parser.add_argument('paths', nargs='+', help='Внешние ERT, текстовые модули или каталоги исходников')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    try:
        report = compare(args.before, args.after, args.paths, suite=args.suite, suite_report=args.suite_report)
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        error = {'schema_version': 1, 'tool': 'impact77', 'fatal_error': str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == 'json' else f'impact77: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == 'json' else '\n'.join(_text(report)))
    return int(report['affected_modules'] > 0)
