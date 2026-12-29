"""Создать файловый проект ERT из проверенного локального набора владельца."""
import argparse
import ctypes
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import struct
import sys

from . import project_init77
from .artifacts import _container, _decode
from .ert_module import ErtError, decompress_module
from .report77 import sha256_bytes

MANIFEST = 'templates.json'
PURPOSES = ('report', 'processing')


def _identifier(value, field):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', value) or value.endswith('.'):
        raise ValueError(f'{field}: нужен идентификатор из 1–64 символов ASCII (буквы, цифры, _, -, точка)')


def _purpose(value):
    if value not in PURPOSES:
        raise ValueError('purpose: допустимы report (отчёт) и processing (обработка)')


def _drive_type(anchor):
    return ctypes.windll.kernel32.GetDriveTypeW(anchor)


def _local_path(value):
    # abspath is lexical. Check the drive before lstat, resolve or lexists.
    name = os.fspath(value)
    windows = PureWindowsPath(name)
    if name.replace('\\', '/').startswith('//') or (windows.drive and (os.name != 'nt' or not windows.is_absolute())):
        raise ValueError('Нужен локальный путь без UNC и имён устройств')
    absolute = os.path.abspath(name)
    if absolute.replace('\\', '/').startswith('//'):
        raise ValueError('Нужен локальный путь без UNC и имён устройств')
    if os.name == 'nt':
        anchor = PureWindowsPath(absolute).anchor
        if not re.fullmatch(r'[A-Za-z]:\\', anchor) or _drive_type(anchor) not in (2, 3, 6):
            raise ValueError(f'Нужен локальный диск, сетевой или неизвестный диск недопустим: {anchor}')
    return Path(absolute)


def _check_plain(path):
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f'Ссылки и точки повторного анализа недопустимы: {part}')
    return info


def _local_directory(path):
    if not stat.S_ISDIR(_check_plain(path).st_mode):
        raise ValueError(f'Нужен локальный каталог: {path}')
    # A drive letter can resolve to a UNC share. Check before using that path.
    return _local_path(path.resolve(strict=True))


def _check_file(path, info, original=None):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError(f'Нужен обычный файл без дополнительных жёстких ссылок: {path}')
    if original is not None and not os.path.samestat(info, original):
        raise ErtError(f'Вход изменился во время создания проекта: {path}')


def _read_local(path, expected=None):
    path = _local_path(path)
    original = _check_plain(path)
    _check_file(path, original, expected)
    with path.open('rb') as stream:
        # A link can lead to the same object. Check both the descriptor and
        # every component of the name after opening, before consuming bytes.
        _check_file(path, os.fstat(stream.fileno()), original)
        _check_file(path, _check_plain(path), original)
        data = stream.read()
        _check_file(path, os.fstat(stream.fileno()), original)
        _check_file(path, _check_plain(path), original)
    return data, original


def _relative_ert(value):
    if not isinstance(value, str) or not value.lower().endswith('.ert'):
        raise ValueError('path: нужен относительный путь к файлу .ert')
    for part in value.split('/'):
        reserved = ntpath.isreserved(part) if hasattr(ntpath, 'isreserved') else PureWindowsPath(part).is_reserved()
        if (not part or part.endswith((' ', '.')) or reserved
                or re.search(r'[\\:*?"<>|\x00-\x1f\ud800-\udfff]', part)):
            raise ValueError('path: недопустимый компонент относительного пути ERT')


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'{MANIFEST}: повторный ключ {key!r}')
        result[key] = value
    return result


def _select(raw, purpose, profile):
    try:
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise ValueError(f'{MANIFEST}: неверный JSON UTF-8: {error}') from error
    if (not isinstance(data, dict) or set(data) != {'schema_version', 'templates'}
            or type(data['schema_version']) is not int or data['schema_version'] != 1
            or not isinstance(data['templates'], list)):
        raise ValueError(f'{MANIFEST}: нужны schema_version = 1 и список templates')
    matches = []
    ids = set()
    for index, item in enumerate(data['templates']):
        if not isinstance(item, dict) or set(item) != {'id', 'purpose', 'profile', 'path', 'sha256'}:
            raise ValueError(f'templates[{index}]: нужны только id, purpose, profile, path, sha256')
        _identifier(item['id'], 'template.id')
        if item['id'] in ids:
            raise ValueError(f'{MANIFEST}: повторный id шаблона {item["id"]}')
        ids.add(item['id'])
        _purpose(item['purpose'])
        _identifier(item['profile'], 'profile')
        _relative_ert(item['path'])
        if not isinstance(item['sha256'], str) or not re.fullmatch(r'[0-9a-fA-F]{64}', item['sha256']):
            raise ValueError(f'{item["id"]}: неверный SHA-256')
        if (item['purpose'], item['profile']) == (purpose, profile):
            matches.append(item)
    if not matches:
        raise ValueError(f'Нет совместимого шаблона для {purpose}, профиль {profile}')
    if len(matches) != 1:
        ids = ', '.join(sorted(item['id'] for item in matches))
        raise ValueError(f'Неоднозначный выбор для {purpose}, профиль {profile}: {ids}')
    return matches[0]


def initialize(*, catalog, purpose, profile, directory, project_id, open_timeout_s,
               calculation_timeout_s, cancel_timeout_s, shutdown_timeout_s, total_timeout_s):
    """Use the owner's manifest as the authority for purpose, compatibility and digest."""
    _purpose(purpose)
    _identifier(profile, 'profile')
    limits = project_init77._project_limits(project_id, open_timeout_s, calculation_timeout_s,
                                            cancel_timeout_s, shutdown_timeout_s, total_timeout_s)
    root = _local_path(catalog)
    target = _local_path(directory)
    root = _local_directory(root)
    # Do not follow the output itself, even if it is a dangling link.
    destination = _local_directory(target.parent) / target.name
    if os.path.lexists(destination):
        raise ErtError(f'Выход уже существует: {destination}')
    if destination.is_relative_to(root):
        raise ValueError('Каталог проекта должен находиться вне набора шаблонов')

    manifest = root / MANIFEST
    description, manifest_info = _read_local(manifest)
    selected = _select(description, purpose, profile)
    template = root / selected['path']
    raw, template_info = _read_local(template)
    if sha256_bytes(raw) != selected['sha256'].lower():
        raise ErtError(f'{selected["id"]}: SHA-256 шаблона не совпадает с {MANIFEST}')
    compound, module, _ = _container(raw)
    source, _ = _decode(decompress_module(compound.read_stream(module)), 'cp1251')
    identities = {template: template_info, manifest: manifest_info}

    def reread(path):
        data, _ = _read_local(path, identities[path])
        return data

    # No runtime scenario or control-42 expectation can be inferred from an ERT.
    report = project_init77._create_project(
        destination, project_id, limits, [(template, raw), (manifest, description)],
        source.encode('utf-8'), {'tests': []}, profile_version=1, extra_files={}, reread=reread)
    report.update(project_id=project_id, purpose=purpose, profile=profile, template_id=selected['id'])
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m harness77.ert_project77', allow_abbrev=False, description=__doc__)
    parser.add_argument('--catalog', required=True, help='Локальный каталог с templates.json')
    parser.add_argument('--purpose', required=True, help='report (отчёт) или processing (обработка)')
    parser.add_argument('--profile', required=True, help='Профиль совместимости из набора')
    parser.add_argument('--directory', required=True, help='Новый каталог проекта')
    parser.add_argument('--id', dest='project_id', required=True)
    for phase in ('open', 'calculation', 'cancel', 'shutdown', 'total'):
        parser.add_argument('--' + phase + '-timeout-s', type=float, required=True)
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = vars(parser.parse_args(argv))
    format_ = args.pop('format')
    try:
        report = initialize(**args)
    except (OSError, ValueError, ErtError, struct.error, RuntimeError) as error:
        report = {'status': 'blocked', 'exit_code': 2, 'platform_checked': False, 'launch_performed': False,
                  'reason': f'{type(error).__name__}: {error}'}
    if format_ == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report['status'] == 'created':
        print(f'ert-project: создан {report["project"]}')
        print(f'{report["purpose"]}, профиль {report["profile"]}, шаблон {report["template_id"]}, '
              f'SHA-256 {report["template"]["sha256"]}')
        print('Запуск и проверка в 1С не выполнялись')
    else:
        print('ert-project: blocked: ' + report['reason'], file=sys.stderr)
    return report['exit_code']


if __name__ == '__main__':
    sys.exit(main())
