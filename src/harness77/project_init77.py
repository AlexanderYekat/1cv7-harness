"""Create a headless or application forms project without replacing existing paths."""
import argparse
from contextvars import ContextVar
import ctypes
import errno
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import tomllib
from types import FunctionType

from . import config77
from .artifacts import _container, _destination, _input
from .config77 import (FILE_FIXTURE_SCHEMA_VERSION, FIXTURE_RECIPE_FILE, JSON_FILE_SCHEMA_VERSION,
                       fixture_parameters, json_inputs)
from .deadlines77 import Deadlines
from .ert_module import ErtError, decompress_module
from .report77 import sha256_bytes

PREFIX = '.harness77-project-'
# _write is also used outside project creation. Keep the stage, identities of
# exclusive creations and parsed profile local to the current operation.
_active_stage = ContextVar('project_stage', default=None)


def _toml(value):
    if isinstance(value, dict):
        return '{ ' + ', '.join(json.dumps(k, ensure_ascii=False) + ' = ' + _toml(v)
                                 for k, v in value.items()) + ' }'
    if isinstance(value, list):
        return '[' + ', '.join(map(_toml, value)) + ']'
    if value is None:
        raise ValueError('scenario: null не поддерживается профилем TOML')
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _scenario(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('scenario: повторный ключ ' + key)
            result[key] = value
        return result

    def constant(value):
        raise ValueError('scenario: недопустимое число ' + value)

    data = json.loads(raw.decode('utf-8'), object_pairs_hook=pairs, parse_constant=constant)
    if not isinstance(data, dict) or set(data) - {'parameters', 'tests'}:
        raise ValueError('scenario: допустимы только parameters и tests')
    tests = data.get('tests')
    if not isinstance(data.get('parameters'), dict) or not isinstance(tests, list) or not tests:
        raise ValueError('scenario: нужны parameters и непустой список tests')
    allowed = {'name', 'command', 'expect', 'description', 'expect_value', 'expect_json', 'expect_json_file', 'json_labels'}
    names = set()
    for test in tests:
        if not isinstance(test, dict) or set(test) - allowed:
            raise ValueError('scenario: неизвестные поля теста')
        for key in ('name', 'command', 'expect'):
            if not isinstance(test.get(key), str) or not test[key].strip():
                raise ValueError('scenario: тест требует непустую строку ' + key)
        if test['name'] in names:
            raise ValueError('scenario: повторное имя теста ' + test['name'])
        names.add(test['name'])
        for key in ('description', 'expect_value', 'expect_json', 'expect_json_file'):
            if key in test and not isinstance(test[key], str):
                raise ValueError('scenario: ' + key + ' должен быть строкой')
    return data


def _rename_new(source, destination):
    """No overwrite race, including when the competing destination is empty."""
    if os.name == 'nt':
        os.rename(source, destination)  # Windows refuses every existing destination.
    elif sys.platform.startswith('linux'):
        library = ctypes.CDLL(None, use_errno=True)
        function = getattr(library, 'renameat2', None)
        if function is None:
            raise OSError(errno.ENOSYS, 'renameat2(RENAME_NOREPLACE) is unavailable')
        function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        function.restype = ctypes.c_int
        if function(-100, os.fsencode(source), -100, os.fsencode(destination), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(destination))
    else:
        raise OSError(errno.ENOTSUP, 'atomic directory publication without replacement is unavailable')


def _register_directory(created, path):
    # mkdir gives us no handle. If the first snapshot fails, the name alone
    # cannot identify the directory for cleanup, even if it reappears.
    created[path] = None
    created[path] = path.stat(follow_symlinks=False)
    _check_entry(path, created, directory=True)


def _register_file(created, path, stream):
    # Only an open descriptor lets us retry for cleanup without adopting a
    # different object that has since taken over the same name.
    created[path] = None
    try:
        created[path] = os.fstat(stream.fileno())
    except OSError:
        try:
            created[path] = os.fstat(stream.fileno())
        except OSError:
            pass  # Never remove an unconfirmed entry by name.
        raise


def _write(path, payload):
    with path.open('xb') as stream:
        active = _active_stage.get()
        if active is not None and path.parent == active[0]:
            _register_file(active[1], path, stream)
        if stream.write(payload) != len(payload):
            raise OSError('Неполная запись файла проекта')
        stream.flush()
        os.fsync(stream.fileno())


def _check_entry(path, created, *, directory=False, stream=None):
    original = created.get(path)
    if original is None:
        raise ErtError('Неизвестен идентификатор временного объекта: ' + str(path))
    current = path.lstat() if stream is None else os.fstat(stream.fileno())
    valid_type = (stat.S_ISDIR(current.st_mode) if directory else
                  stat.S_ISREG(current.st_mode) and current.st_nlink == 1)
    if (not valid_type or getattr(current, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not os.path.samestat(current, original)):
        raise ErtError('Не подтверждён объект временного каталога проекта: ' + str(path))


def _verify_stage(stage, created, payloads):
    _check_entry(stage, created, directory=True)
    for name, payload in payloads.items():
        path = stage / name
        _check_entry(path, created)
        with path.open('rb') as stream:
            # A replacement between lstat and open must not be read.
            _check_entry(path, created, stream=stream)
            _check_entry(path, created)
            if stream.read() != payload:
                raise ErtError('Перечитанные байты проекта отличаются: ' + name)
    # Also check names and membership after reading the files.
    _check_entry(stage, created, directory=True)
    config = stage / 'configuration'
    _check_entry(config, created, directory=True)
    for name in payloads:
        _check_entry(stage / name, created)
    if set(stage.iterdir()) != created.keys() - {stage} or any(config.iterdir()):
        raise ErtError('Изменился состав временного каталога проекта: ' + str(stage))


def load_project(path):
    """Validate the verified TOML snapshot without opening its name again."""
    active = _active_stage.get()
    if active is None:
        return config77.load_project(path)
    stage, _, profile = active
    if path != stage / 'project.toml':
        raise ErtError('Неверный путь подготовленного профиля: ' + str(path))

    # Like project_status77._project, give the standard validator an already
    # parsed (data, path) pair, without changing config77 in other callers.
    validator = config77.load_project
    namespace = {**validator.__globals__, '_load_toml': lambda snapshot: snapshot}
    loader = FunctionType(validator.__code__, namespace, validator.__name__, validator.__defaults__, validator.__closure__)
    return loader((profile, path))


def _cleanup(stage, parent, created):
    _check_entry(stage, created, directory=True)
    if not stage.name.startswith(PREFIX) or stage.resolve().parent != parent.resolve():
        raise OSError('Не подтверждён временный каталог проекта: ' + str(stage))
    problems = []
    for path in reversed(created):
        try:
            directory = path == stage or path == stage / 'configuration'
            _check_entry(path, created, directory=directory)
            if directory:
                path.rmdir()
            else:
                path.unlink()
        except FileNotFoundError:
            continue
        except (OSError, ErtError) as error:
            problems.append(f'{path}: {error}')
    if problems:
        raise OSError(' | '.join(problems))


def _project_limits(project_id, open_timeout_s, calculation_timeout_s, cancel_timeout_s,
                    shutdown_timeout_s, total_timeout_s):
    if not isinstance(project_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', project_id) or project_id.endswith('.'):
        raise ValueError('id: нужны 1–64 ASCII-буквы/цифры, точка, дефис или подчёркивание; начало — буква/цифра')
    reserved = {'CON', 'PRN', 'AUX', 'NUL', *('COM' + str(i) for i in range(1, 10)), *('LPT' + str(i) for i in range(1, 10))}
    if project_id.split('.')[0].upper() in reserved:
        raise ValueError('id: зарезервированное имя файла Windows')
    deadlines = Deadlines.create(open_s=open_timeout_s, calculation_s=calculation_timeout_s,
                                cancel_s=cancel_timeout_s, shutdown_s=shutdown_timeout_s, total_s=total_timeout_s)
    limits = {name + '_timeout_s': deadlines.limit(name) for name in ('open', 'calculation', 'cancel', 'shutdown')}
    limits['total_timeout_s'] = deadlines.total_s
    return limits


def initialize(*, directory, project_id, template, open_timeout_s, calculation_timeout_s,
               cancel_timeout_s, shutdown_timeout_s, total_timeout_s, runtime='headless',
               source=None, scenario=None, fixture_kind=None, fixture_recipe=None):
    destination = _destination(directory)
    if runtime not in ('headless', 'forms'):
        raise ValueError('runtime: допустимы headless и forms')
    if runtime == 'forms' and (source is None or scenario is None):
        raise ValueError('forms требует --source и --scenario')
    if runtime == 'headless' and (source is not None or scenario is not None):
        raise ValueError('--source и --scenario допустимы только с --runtime forms')
    if fixture_kind is None and fixture_recipe is not None:
        raise ValueError('--fixture-recipe требует --fixture-kind')
    if fixture_kind is not None and runtime != 'forms':
        raise ValueError('--fixture-kind допустим только с --runtime forms')
    limits = _project_limits(project_id, open_timeout_s, calculation_timeout_s, cancel_timeout_s,
                             shutdown_timeout_s, total_timeout_s)
    original, raw = _input(template)
    inputs = [(original, raw)]
    compound, module, _ = _container(raw)
    decompress_module(compound.read_stream(module)).decode('cp1251')
    platform = {'tests': [{'name': 'control-42', 'command': 'execute', 'expect': 'passed', 'expect_value': '42'}]}
    profile_version = 1 if runtime == 'headless' else 2
    fixture_payloads = {}
    recipe_evidence = None
    if runtime == 'forms':
        source_path, source_bytes = _input(source)
        scenario_path, scenario_bytes = _input(scenario)
        inputs += [(source_path, source_bytes), (scenario_path, scenario_bytes)]
        platform = _scenario(scenario_bytes)
        if 'steps_file' in platform['parameters'] or any('expect_json_file' in t for t in platform['tests']):
            profile_version = JSON_FILE_SCHEMA_VERSION
            _, _, referenced = json_inputs(platform['parameters'], platform['tests'], scenario_path.parent, profile_version)
            expected_count = sum(i.test_index is not None for i in referenced)
            for item in referenced:
                name = ('steps.json' if item.test_index is None else 'expected.json' if expected_count == 1
                        else f'expected-{item.test_index + 1:04d}.json')
                fixture_payloads[name] = item.content
                inputs.append((item.path, item.content))
                target = platform['parameters'] if item.test_index is None else platform['tests'][item.test_index]
                target[item.role + '_file'] = name
        parameters = platform['parameters']
        if fixture_kind is not None:
            # The renderer uses this module's atomic directory helpers for its CLI.
            from .fixture_render77 import DOCUMENTS, KINDS, read_recipe, render

            if fixture_kind not in KINDS:
                raise ValueError('--fixture-kind: допустимы services и invoice')
            if any(key in parameters for key in ('fixture_setup', 'fixture_verify',
                                                'fixture_setup_file', 'fixture_verify_file')):
                raise ValueError('--fixture-kind нельзя сочетать с fixture_setup или fixture_verify в сценарии')
            form = parameters.get('form_object')
            expected_form = 'Документ.' + DOCUMENTS[fixture_kind]
            if not isinstance(form, str) or form.casefold() != expected_form.casefold():
                raise ValueError('--fixture-kind требует form_object = ' + expected_form)
            if parameters.get('fixture_mode', 'existing') != 'existing':
                raise ValueError('--fixture-kind требует fixture_mode = existing')
            if not any(test['command'] == 'verify' for test in platform['tests']):
                raise ValueError('--fixture-kind требует тест с command = verify')
            recipe_bytes, recipe_path, evidence = read_recipe(fixture_kind, fixture_recipe)
            fixture_payloads.update(render(fixture_kind, recipe_bytes))
            recipe_name = FIXTURE_RECIPE_FILE
            fixture_payloads[recipe_name] = recipe_bytes
            if recipe_path is not None:
                inputs.append((recipe_path, recipe_bytes))
            recipe_evidence = {'kind': fixture_kind, **evidence, 'file': recipe_name}
            parameters.update(fixture_mode='existing', fixture_setup_file='fixture.1s', fixture_verify_file='reader.1s')
            profile_version = max(profile_version, FILE_FIXTURE_SCHEMA_VERSION)
        elif any(key in parameters for key in ('fixture_setup_file', 'fixture_verify_file')):
            profile_version = max(profile_version, FILE_FIXTURE_SCHEMA_VERSION)
            _, referenced = fixture_parameters(platform['parameters'], scenario_path.parent, profile_version)
            for item in referenced:
                name = 'fixture.1s' if item.role == 'fixture_setup' else 'reader.1s'
                fixture_payloads[name] = item.content
                inputs.append((item.path, item.content))
                platform['parameters'][item.role + '_file'] = name
        if fixture_payloads:
            scenario_bytes = (json.dumps(platform, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
        fixture_payloads['scenario.json'] = scenario_bytes
    else:
        source_bytes = files('harness77').joinpath('project_headless77.1s').read_bytes()
    report = _create_project(destination, project_id, limits, inputs, source_bytes, platform,
                             profile_version=profile_version, extra_files=fixture_payloads)
    report['runtime'] = runtime
    if recipe_evidence is not None:
        report['fixture_recipe'] = recipe_evidence
    return report


def _create_project(destination, project_id, limits, inputs, source_bytes, platform, *,
                    profile_version, extra_files, reread=None):
    """First input is the template. Publish exactly the snapshots checked by the caller."""
    original, raw = inputs[0]
    source_text = source_bytes.decode('utf-8')
    source_text.encode('cp1251', errors='strict')
    if not source_text.strip():
        raise ValueError('source: пустой модуль')
    text = ('schema_version = ' + str(profile_version) + '\n\n[project]\nid = ' + json.dumps(project_id) + '\n\n'
            '[build]\ntemplate = "template.ert"\nsource = "module.1s"\nencoding = "utf-8"\n\n'
            '[configuration]\nmodules = "configuration"\n\n'
            '[platform]\n' + ''.join(key + ' = ' + _toml(value) + '\n' for key, value in platform.items()) + '\n'
            '[deadlines]\n' + ''.join(key + ' = ' + json.dumps(value, allow_nan=False) + '\n' for key, value in limits.items()))
    profile = tomllib.loads(text)
    payloads = {'project.toml': text.encode('utf-8'), 'module.1s': source_bytes, 'template.ert': raw}
    payloads.update(extra_files)
    stage = Path(tempfile.mkdtemp(prefix=PREFIX, dir=destination.parent))
    created = {}
    try:
        _register_directory(created, stage)
        config = stage / 'configuration'
        config.mkdir()
        _register_directory(created, config)
        token = _active_stage.set((stage, created, profile))
        try:
            for name, payload in payloads.items():
                _write(stage / name, payload)
            _verify_stage(stage, created, payloads)
            try:
                project = load_project(stage / 'project.toml')
            except (AttributeError, TypeError) as error:
                raise ErtError(f'Ошибка проверки project.toml: {error}') from error
        finally:
            _active_stage.reset(token)
        if project.template != stage / 'template.ert' or project.source != stage / 'module.1s' or project.configuration != stage / 'configuration':
            raise ErtError('Неверные относительные пути проекта')
        for path, data in inputs:
            if (reread(path) if reread else path.read_bytes()) != data:
                raise ErtError('Шаблон изменился или другой вход изменился во время создания проекта: ' + str(path))
        _verify_stage(stage, created, payloads)
        _rename_new(stage, destination)
    except BaseException as error:
        try:
            _cleanup(stage, destination.parent, created)
        except (OSError, ErtError) as failure:
            message = f'{error}. Не удалось очистить временный каталог {stage}: {failure}'
            if isinstance(error, OSError):
                raise type(error)(message) from error
            raise ErtError(message) from error
        raise
    report = {'status': 'created', 'exit_code': 0, 'platform_checked': False, 'launch_performed': False,
            'directory': str(destination), 'project': str(destination / 'project.toml'),
            'inputs': [{'path': str(path), 'sha256': sha256_bytes(data), 'size_bytes': len(data)} for path, data in inputs],
            'files': {name: {'sha256': sha256_bytes(data), 'size_bytes': len(data)} for name, data in payloads.items()},
            'directories': ['configuration'], 'template': {'path': str(original), 'sha256': sha256_bytes(raw)},
            'reason': None}
    return report


def main(argv=None):
    from .fixture_render77 import KINDS

    parser = argparse.ArgumentParser(prog='harness77 project-init', allow_abbrev=False, description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--id', dest='project_id', required=True)
    parser.add_argument('--template', type=Path, required=True)
    parser.add_argument('--runtime', choices=('headless', 'forms'), default='headless')
    parser.add_argument('--source', type=Path, help='UTF-8 модуль прикладного forms-проекта')
    parser.add_argument('--scenario', type=Path, help='UTF-8 JSON с parameters и tests для forms')
    parser.add_argument('--fixture-kind', choices=KINDS, help='создать fixture и reader для forms')
    parser.add_argument('--fixture-recipe', type=Path, help='UTF-8 TOML, по умолчанию образец из пакета')
    for phase in ('open', 'calculation', 'cancel', 'shutdown', 'total'):
        parser.add_argument('--' + phase + '-timeout-s', type=float, required=True)
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    args = vars(parser.parse_args(argv))
    format_ = args.pop('format')
    try:
        report = initialize(**args)
    except (OSError, ValueError, ErtError) as error:
        report = {'status': 'blocked', 'exit_code': 2, 'platform_checked': False, 'launch_performed': False,
                  'reason': f'{type(error).__name__}: {error}'}
    if format_ == 'json':
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report['status'] == 'created':
        print('project-init: создан ' + report['project'])
        print('Проверка: ' + ('прикладной forms-сценарий' if report['runtime'] == 'forms' else 'execute ожидает 42')
              + '; запуск 1С не выполнялся')
    else:
        print('project-init: blocked: ' + report['reason'], file=sys.stderr)
    return report['exit_code']
