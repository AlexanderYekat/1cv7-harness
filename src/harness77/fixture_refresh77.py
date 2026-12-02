"""Update or recover the generated pair in a recipe project."""
import argparse
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import stat
import sys
import tomllib

from .artifacts import _input, _unchanged
from .config77 import FILE_FIXTURE_SCHEMA_VERSION, FIXTURE_RECIPE_FILE, FIXTURE_REFRESH_LOCK, JSON_FILE_SCHEMA_VERSION
from .ert_module import ErtError
from .fixture_render77 import DOCUMENTS, read_recipe, render
from .project_init77 import _write
from .report77 import sha256_bytes

FILES = ('fixture.1s', 'reader.1s', FIXTURE_RECIPE_FILE)
JOURNAL = 'transaction.json'
PENDING_JOURNAL = 'pending-transaction.json'
STAGED = tuple(prefix + name for prefix in ('new-', 'old-', 'restore-') for name in FILES)


class RefreshConflict(ValueError):
    def __init__(self, names, message='Файлы отличаются от генерации по сохранённому рецепту'):
        self.files = names
        super().__init__(message + ': ' + ', '.join(names))


@contextmanager
def _project_mutex(parent):
    """Serialize writers without leaving a guard file in the project."""
    busy = f'Другой процесс обновляет или восстанавливает fixture: {parent}'
    if os.name != 'nt':
        import fcntl
        descriptor = os.open(parent, os.O_RDONLY)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    raise OSError(busy) from None
                raise
            yield
        finally:
            os.close(descriptor)
        return

    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    key = sha256_bytes(os.path.normcase(str(parent)).encode('utf-8'))
    handle = kernel.CreateMutexW(None, False, 'Global\\harness77-fixture-' + key)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, 0)
        if result == 258:  # WAIT_TIMEOUT
            raise OSError(busy)
        if result not in (0, 128):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def _kind(profile):
    data = tomllib.loads(profile.decode('utf-8-sig'))
    platform = data.get('platform')
    parameters = platform.get('parameters') if isinstance(platform, dict) else None
    if (data.get('schema_version') not in (FILE_FIXTURE_SCHEMA_VERSION, JSON_FILE_SCHEMA_VERSION)
            or not isinstance(parameters, dict)
            or parameters.get('fixture_mode') != 'existing'
            or parameters.get('fixture_setup_file') != 'fixture.1s'
            or parameters.get('fixture_verify_file') != 'reader.1s'
            or 'fixture_setup' in parameters or 'fixture_verify' in parameters):
        raise ValueError('Нужен профиль проекта, подготовленного project-init --fixture-kind')
    form = parameters.get('form_object')
    if isinstance(form, str):
        for kind, document in DOCUMENTS.items():
            if form.casefold() == ('Документ.' + document).casefold():
                return kind
    raise ValueError('form_object не соответствует рецепту services или invoice')


def _read(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or _reparse(info):
        raise ValueError('Нужен обычный файл проекта: ' + path.name)
    return path.read_bytes()


def _reparse(info):
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _lock_entries(lock):
    info = lock.lstat()
    if not stat.S_ISDIR(info.st_mode) or _reparse(info):
        raise ValueError(f'Нужен обычный каталог блокировки: {lock}')
    entries = {child.name for child in lock.iterdir()}
    unknown = entries - {*STAGED, JOURNAL, PENDING_JOURNAL}
    if unknown:
        raise ValueError('Неизвестные файлы в каталоге блокировки: ' + ', '.join(sorted(unknown)))
    for name in entries:
        child = lock / name
        info = child.lstat()
        if not stat.S_ISREG(info.st_mode) or _reparse(info):
            raise ValueError('Нужен обычный файл блокировки: ' + name)
    return entries


def _cleanup(lock):
    entries = _lock_entries(lock)
    for name in (*STAGED, PENDING_JOURNAL, JOURNAL):
        if name in entries:
            (lock / name).unlink()
    lock.rmdir()


def _generated(kind, recipe):
    return {**render(kind, recipe), FIXTURE_RECIPE_FILE: recipe}


def _hashes(files):
    return {name: {'sha256': sha256_bytes(data), 'size_bytes': len(data)} for name, data in files.items()}


def _journal(profile, profile_bytes, old, new):
    return {'version': 1, 'profile': profile.name, 'profile_sha256': sha256_bytes(profile_bytes),
            'old_recipe': old[FIXTURE_RECIPE_FILE].decode('utf-8'),
            'new_recipe': new[FIXTURE_RECIPE_FILE].decode('utf-8'),
            'old_files': _hashes(old), 'new_files': _hashes(new)}


def _save_journal(lock, transaction):
    temp = lock / PENDING_JOURNAL
    _write(temp, json.dumps(transaction, ensure_ascii=False).encode('utf-8'))
    temp.replace(lock / JOURNAL)


def _versions(lock, entries, kind, profile, profile_bytes, current):
    if JOURNAL in entries:
        data = json.loads(_read(lock / JOURNAL))
        if not isinstance(data, dict) or not all(isinstance(data.get(key), str) for key in ('old_recipe', 'new_recipe')):
            raise ValueError('Некорректный журнал обновления fixture')
        old = _generated(kind, data['old_recipe'].encode('utf-8'))
        new = _generated(kind, data['new_recipe'].encode('utf-8'))
        if data != _journal(profile, profile_bytes, old, new):
            raise ValueError('Профиль или контрольные суммы не совпадают с журналом обновления')
    else:
        # 0.18 staged the recipes and bodies without a journal. The recipe
        # is replaced last and rolled back first.
        old_recipe = 'old-' + FIXTURE_RECIPE_FILE
        new_recipe = 'new-' + FIXTURE_RECIPE_FILE
        old = _generated(kind, _read(lock / old_recipe) if old_recipe in entries else current[FIXTURE_RECIPE_FILE])
        new = _generated(kind, _read(lock / new_recipe) if new_recipe in entries else current[FIXTURE_RECIPE_FILE])
    for prefix, version in (('old-', old), ('new-', new)):
        for name in FILES:
            staged = prefix + name
            if staged in entries and _read(lock / staged) != version[name]:
                raise ValueError('Резервный файл не совпадает с рецептом: ' + staged)
    return old, new


def _current(parent):
    return {name: _read(parent / name) for name in FILES}


def _verify_current(parent, expected):
    current = _current(parent)
    modified = [name for name in FILES if current[name] != expected[name]]
    if modified:
        raise RefreshConflict(modified)


def refresh(*, project, recipe):
    profile, profile_bytes = _input(project)
    kind = _kind(profile_bytes)
    parent = profile.parent
    recipe_bytes, recipe_path, source = read_recipe(kind, recipe)
    if recipe_path in {parent / name for name in FILES} | {profile}:
        raise ValueError('--recipe: нужен отдельный файл, fixture-recipe.toml хранит предыдущий рецепт')
    new = _generated(kind, recipe_bytes)
    with _project_mutex(parent):
        changed = _refresh(profile, profile_bytes, recipe_path, kind, new)
    return {'status': 'updated' if changed else 'unchanged', 'exit_code': 0, 'project': str(profile),
            'kind': kind, 'platform_checked': False, 'launch_performed': False, 'recipe': source,
            'changed': changed, 'files': _hashes(new), 'reason': None}


def _refresh(profile, profile_bytes, recipe_path, kind, new):
    parent = profile.parent
    lock = parent / FIXTURE_REFRESH_LOCK
    try:
        lock.mkdir()
    except FileExistsError:
        raise OSError(f'Обновление fixture не завершено: {lock}') from None
    keep_lock = False
    try:
        old = _current(parent)
        expected = render(kind, old[FIXTURE_RECIPE_FILE])
        modified = [name for name, payload in expected.items() if old[name] != payload]
        if modified:
            raise RefreshConflict(modified)
        changed = [name for name in FILES if old[name] != new[name]]
        for name in changed:
            for prefix, content in (('new-', new[name]), ('old-', old[name])):
                stage = lock / (prefix + name)
                _write(stage, content)
                if stage.read_bytes() != content:
                    raise OSError(f'Данные временного файла отличаются: {name}')
        _unchanged([(profile, profile_bytes), (recipe_path, new[FIXTURE_RECIPE_FILE])])
        _verify_current(parent, old)
        if changed:
            _save_journal(lock, _journal(profile, profile_bytes, old, new))
        attempted = []
        try:
            for name in changed:
                target = parent / name
                if _read(target) != old[name]:
                    raise RefreshConflict([name])
                attempted.append(name)
                (lock / ('new-' + name)).replace(target)
            _verify_current(parent, new)
        except BaseException:
            # Ctrl+C can arrive after a replace succeeds but before Python resumes.
            keep_lock = True
            failures = []
            for name in reversed(attempted):
                target = parent / name
                try:
                    current = _read(target)
                    if current == old[name]:
                        continue
                    if current != new[name]:
                        raise RefreshConflict([name])
                    (lock / ('old-' + name)).replace(target)
                except (OSError, ValueError) as error:
                    failures.append(f'{name}: {error}')
            if failures:
                raise OSError(f'Не удалось откатить обновление. Резервные файлы: {lock}. ' + ', '.join(failures))
            keep_lock = False
            raise
    finally:
        if not keep_lock:
            _cleanup(lock)
    return changed


def recover(*, project):
    profile, profile_bytes = _input(project)
    kind = _kind(profile_bytes)
    parent = profile.parent
    lock = parent / FIXTURE_REFRESH_LOCK
    with _project_mutex(parent):
        _unchanged([(profile, profile_bytes)])
        current = _current(parent)
        if os.path.lexists(lock):
            old, restored = _recover(profile, profile_bytes, kind, lock, current)
            status = 'recovered'
        else:
            old = _generated(kind, current[FIXTURE_RECIPE_FILE])
            _verify_current(parent, old)
            status, restored = 'unchanged', []
    return {'status': status, 'exit_code': 0, 'project': str(profile), 'kind': kind,
            'platform_checked': False, 'launch_performed': False, 'changed': restored,
            'files': _hashes(old), 'reason': None}


def _recover(profile, profile_bytes, kind, lock, current):
    parent = profile.parent
    entries = _lock_entries(lock)
    old, new = _versions(lock, entries, kind, profile, profile_bytes, current)
    conflicts = [name for name in FILES if current[name] not in (old[name], new[name])]
    if conflicts:
        raise RefreshConflict(conflicts, 'Файлы не совпадают ни с одной версией из обновления')
    # Before replacing a legacy target, preserve both versions for retries.
    if JOURNAL not in entries:
        (lock / PENDING_JOURNAL).unlink(missing_ok=True)
        _save_journal(lock, _journal(profile, profile_bytes, old, new))
    restored = [name for name in FILES if current[name] != old[name]]
    for name in reversed(restored):
        stage = lock / ('restore-' + name)
        stage.unlink(missing_ok=True)
        _write(stage, old[name])
        if _read(stage) != old[name]:
            raise OSError(f'Данные временного файла отличаются: {name}')
        target = parent / name
        if _read(target) != current[name]:
            raise RefreshConflict([name], 'Файл изменился во время восстановления')
        stage.replace(target)
    _verify_current(parent, old)
    _unchanged([(profile, profile_bytes)])
    _cleanup(lock)
    return old, restored


def main(argv=None, *, recovery=False):
    command = 'fixture-recover' if recovery else 'fixture-refresh'
    parser = argparse.ArgumentParser(prog='harness77 ' + command, allow_abbrev=False, description=__doc__)
    parser.add_argument('--project', type=Path, required=True, help='профиль project.toml')
    if not recovery:
        parser.add_argument('--recipe', type=Path, required=True, help='новый рецепт в отдельном файле TOML')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = parser.parse_args(argv)
    try:
        report = recover(project=args.project) if recovery else refresh(project=args.project, recipe=args.recipe)
    except (OSError, ValueError, ErtError) as error:
        report = {'status': 'blocked', 'exit_code': 2, 'platform_checked': False, 'launch_performed': False,
                  'reason': f'{type(error).__name__}: {error}'}
        if isinstance(error, RefreshConflict):
            report['conflicts'] = error.files
    if args.format == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report['status'] == 'blocked':
        print(command + ': blocked: ' + report['reason'], file=sys.stderr)
    elif report['status'] == 'recovered':
        print(command + ': обновление восстановлено' + (': ' + ', '.join(report['changed']) if report['changed'] else ''))
    elif report['changed']:
        print(command + ': обновлены ' + ', '.join(report['changed']))
    else:
        print(command + ': файлы совпадают с рецептом')
    return report['exit_code']
