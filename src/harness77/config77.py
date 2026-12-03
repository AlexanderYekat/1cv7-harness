"""Explicit project and stand profiles (TOML); no machine paths in the core.

The project profile describes the sources, the ERT template and the expected
test outcomes. The stand profile describes one local installation: backend,
paths, selected existing base and pinned hashes. Relative paths resolve from the
profile's own directory, not the shell's working directory. Secrets (passwords)
are never stored; machine paths and the base path are redacted from the portable
report and represented by role, basename and a salted-free SHA-256 tag instead.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
import tomllib

from .deadlines77 import Deadlines, PHASES

SCHEMA_VERSION = 1
PROJECT_SCHEMA_VERSION = 2
FILE_FIXTURE_SCHEMA_VERSION = 3
JSON_FILE_SCHEMA_VERSION = 4
FIXTURE_RECIPE_FILE = 'fixture-recipe.toml'
FIXTURE_REFRESH_LOCK = '.harness77-fixture-refresh.lock'
BACKENDS = ("native", "simulation", "import")
TIMEOUT_KEYS = {"open": "open_timeout_s", "calculation": "calculation_timeout_s",
                "cancel": "cancel_timeout_s", "shutdown": "shutdown_timeout_s",
                "total": "total_timeout_s"}


class ConfigError(ValueError):
    """Readable error for an invalid or incomplete profile."""


class InputFileError(ConfigError):
    """An external project input was refused before any platform operation."""


class FixtureFileError(InputFileError):
    """A fixture input was refused before any platform operation."""


class JsonFileError(InputFileError):
    """A steps or expected JSON input is invalid."""


@dataclass(frozen=True)
class FixtureFile:
    role: str
    path: Path
    content: bytes

    def public(self):
        return {'role': self.role, 'source': path_tag(self.path), 'encoding': 'utf-8',
                'sha256': hashlib.sha256(self.content).hexdigest(), 'size_bytes': len(self.content)}


@dataclass(frozen=True)
class JsonFile(FixtureFile):
    test_index: int | None = None

    def public(self):
        return {**super().public(), **({'test_index': self.test_index} if self.test_index is not None else {})}

    @property
    def snapshot_name(self):
        return 'steps.json' if self.test_index is None else f'test-{self.test_index + 1:04d}.expected.json'


def json_inputs(parameters, tests, base_dir, version):
    """Resolve file declarations to the same effective values as inline profiles."""
    from .structured77 import MAX_BYTES, parse, validate
    effective, tests, inputs = dict(parameters), [dict(t) if isinstance(t, dict) else t for t in tests], []

    def read_file(role, value, index=None):
        if version != JSON_FILE_SCHEMA_VERSION:
            raise JsonFileError(f'{role}_file: требуется schema_version = {JSON_FILE_SCHEMA_VERSION}')
        path = _resolve(base_dir, value, role + '_file').resolve(strict=True)
        if not path.is_file():
            raise ValueError('ожидается обычный файл')
        with path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError('JSON exceeds 1 MiB')
        if raw.startswith(b'\xef\xbb\xbf'):
            raise ValueError('нужен UTF-8 без BOM')
        text = raw.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        value = parse(text)
        inputs.append(JsonFile(role, path, raw, index))
        return text, value

    where = 'steps_file'
    try:
        if 'steps_file' in effective:
            if 'steps' in effective:
                raise ValueError('нельзя одновременно задавать steps и steps_file')
            text, value = read_file('steps', effective.pop('steps_file'))
            # Operation semantics and metadata continue to use the native preflight.
            if not isinstance(value, list) or not value or not all(isinstance(x, dict) and x for x in value):
                raise ValueError('steps: нужен непустой JSON-массив непустых объектов')
            steps = json.loads(text)
            if not _parameter(steps):
                raise ValueError('steps: значения полей должны быть скалярами (items в check_combo и menu — массив строк)')
            json.dumps(steps, allow_nan=False)
            effective['steps'] = steps
        for index, test in enumerate(tests):
            if not isinstance(test, dict) or 'expect_json_file' not in test:
                continue
            where = f'tests[{index}].expect_json_file'
            if 'expect_json' in test or 'expect_value' in test or test.get('expect') != 'passed':
                raise ValueError('expect_json_file требует expect=passed, без expect_json/expect_value')
            text, _ = read_file('expect_json', test.pop('expect_json_file'), index)
            validate(text, test.get('json_labels', {}))
            test['expect_json'] = text
    except (OSError, ValueError, RuntimeError) as error:
        raise JsonFileError(f'{where}: {type(error).__name__}: {error}') from None
    return effective, tests, tuple(inputs)


def _fixture_state(base_dir):
    """Detect refresh even if it finishes (or rolls back) between the two reads."""
    lock = base_dir / FIXTURE_REFRESH_LOCK
    if os.path.lexists(lock):
        raise FixtureFileError(f'Обновление fixture не завершено: {lock}')
    recipe = base_dir / FIXTURE_RECIPE_FILE
    if not os.path.lexists(recipe):
        return None
    entries = []
    for path in (recipe, base_dir / 'fixture.1s', base_dir / 'reader.1s'):
        try:
            stat = path.stat()
            entries.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
        except FileNotFoundError:
            entries.append(None)
        except OSError as error:
            raise FixtureFileError(f'Не удалось проверить состояние fixture: {error}') from None
    if os.path.lexists(lock):
        raise FixtureFileError(f'Обновление fixture не завершено: {lock}')
    return tuple(entries)


def fixture_parameters(parameters, base_dir, version):
    """Read each explicit file once; keep its exact bytes for execution evidence."""
    effective, inputs = dict(parameters), []
    has_files = 'fixture_setup_file' in parameters or 'fixture_verify_file' in parameters
    before = _fixture_state(base_dir) if has_files else None
    for role in ('fixture_setup', 'fixture_verify'):
        key = role + '_file'
        if key not in parameters:
            continue
        if version not in (FILE_FIXTURE_SCHEMA_VERSION, JSON_FILE_SCHEMA_VERSION):
            raise FixtureFileError(f'{key}: требуется schema_version = {FILE_FIXTURE_SCHEMA_VERSION}')
        if role in parameters:
            raise FixtureFileError(f'{key}: нельзя одновременно задавать {role} и {key}')
        try:
            path = _resolve(base_dir, parameters[key], key).resolve(strict=True)
            if not path.is_file():
                raise ValueError('ожидается обычный файл')
            raw = path.read_bytes()
            if raw.startswith(b'\xef\xbb\xbf'):
                raise ValueError('нужен UTF-8 без BOM')
            text = raw.decode('utf-8', errors='strict')
            if not text.strip() or '\0' in text:
                raise ValueError('нужно непустое тело функции без NUL')
            text.encode('cp1251', errors='strict')
        except (OSError, ValueError, RuntimeError) as error:
            raise FixtureFileError(f'{key}: {type(error).__name__}: {error}') from None
        effective.pop(key)
        effective[role] = text.replace('\r\n', '\n').replace('\r', '\n')
        inputs.append(FixtureFile(role, path, raw))
    if has_files and before != _fixture_state(base_dir):
        raise FixtureFileError('Fixture изменился во время чтения; повторите запуск')
    return effective, tuple(inputs)


def refresh_fixture_files(project):
    """A retained ProjectProfile must also observe edits before its next execute()."""
    if not project.fixture_files:
        return project
    declared = dict(project.parameters)
    for item in project.fixture_files:
        declared.pop(item.role, None)
        declared[item.role + '_file'] = str(item.path)
    parameters, inputs = fixture_parameters(declared, project.path.parent, FILE_FIXTURE_SCHEMA_VERSION)
    return replace(project, parameters=parameters, fixture_files=inputs)


def refresh_project_files(project):
    project = refresh_fixture_files(project)
    if project.print_forms:
        from .print_forms77 import PrintForm
        try:
            forms = tuple(PrintForm.load(form.path, form.documents, form.title, form.button) for form in project.print_forms)
        except (OSError, ValueError) as error:
            raise InputFileError(f"configuration.print_forms: {error}") from error
        project = replace(project, print_forms=forms)
    if not project.json_files:
        return project
    parameters, tests = dict(project.parameters), [dict(t) for t in project.tests]
    for item in project.json_files:
        target = parameters if item.test_index is None else tests[item.test_index]
        target.pop(item.role, None)
        target[item.role + '_file'] = str(item.path)
    parameters, tests, inputs = json_inputs(parameters, tests, project.path.parent, JSON_FILE_SCHEMA_VERSION)
    return replace(project, parameters=parameters, tests=tuple(tests), json_files=inputs)


def _load_toml(path):
    path = Path(path).resolve(strict=True)
    if not path.is_file():
        raise ConfigError(f"Профиль должен быть файлом TOML: {path}")
    try:
        with path.open("rb") as stream:
            return tomllib.load(stream), path
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise ConfigError(f"Не прочитан профиль {path}: {exc}") from exc


def _require(table, key, where):
    if key not in table:
        raise ConfigError(f"{where}: отсутствует обязательный ключ '{key}'")
    return table[key]


def _resolve(base_dir, value, where):
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where}: путь должен быть непустой строкой")
    path = Path(value)
    return path if path.is_absolute() else (base_dir / path)


SCALAR = (str, int, float, bool)


def _parameter(value):
    """A launcher parameter: a scalar, or an array of scalars or of tables of scalars (task 025, steps)."""
    if isinstance(value, SCALAR):
        return True
    return isinstance(value, list) and all(
        isinstance(item, SCALAR) or isinstance(item, dict) and all(
            isinstance(v, SCALAR) or k == 'items' and ('check_combo' in item or 'menu' in item)
            and isinstance(v, list) and len(v) <= 1000
            and all(isinstance(text, str) and len(text) <= 4096 and '\0' not in text for text in v)
            for k, v in item.items())
        for item in value)


def path_tag(path):
    """Role-free, reversible-free identifier for a local path in the report."""
    text = str(path)
    return {"name": Path(text).name, "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


@dataclass(frozen=True)
class ProjectProfile:
    path: Path
    project_id: str
    template: Path
    source: Path
    encoding: str
    legacy_normalize: bool
    globals: tuple
    allow: tuple
    strict: bool
    tests: tuple
    deadlines_raw: dict
    # Application parameters for the stand launcher, e.g. a report window.
    parameters: dict = field(default_factory=dict)
    # Form description (task 008); None keeps the template's form.
    form: Path | None = None
    # Visual checks of the form against approved baselines (task 010).
    visual: object | None = None
    # 1Cv7.MD numbering the named kinds of reference fields (task 012); None: the stand base's.
    metadata: Path | None = None
    # Changed modules of the stand base's 1Cv7.MD (task 021, md-extract layout): the run builds the
    # configuration and checks it on a copy of the base; keep_copy leaves the copy in the run.
    configuration: Path | None = None
    keep_copy: bool = False
    fixture_files: tuple[FixtureFile, ...] = ()
    json_files: tuple[JsonFile, ...] = ()
    print_forms: tuple = ()

    @property
    def uses_base_copy(self):
        return self.configuration is not None or bool(self.print_forms)

    def public(self):
        return {"project_id": self.project_id, "profile": path_tag(self.path),
                "template": path_tag(self.template), "source": path_tag(self.source),
                "form": path_tag(self.form) if self.form is not None else None,
                "metadata": path_tag(self.metadata) if self.metadata is not None else None,
                "configuration": ({"modules": path_tag(self.configuration) if self.configuration else None,
                                   "keep_copy": self.keep_copy,
                                   **({"print_forms": [form.public() for form in self.print_forms]} if self.print_forms else {})}
                                  if self.uses_base_copy else None),
                "encoding": self.encoding, "legacy_normalize": self.legacy_normalize,
                "analysis": {"globals": [path_tag(p) for p in self.globals],
                             "allow": list(self.allow), "strict": self.strict},
                "tests": [dict(t) for t in self.tests], "parameters": dict(self.parameters),
                "visual": self.visual.public() if self.visual is not None else None,
                **({'fixture_files': [item.public() for item in self.fixture_files]} if self.fixture_files else {}),
                **({'json_files': [item.public() for item in self.json_files]} if self.json_files else {})}

    def commands(self):
        """Commands of the declared tests, in declaration order, without repeats."""
        return list(dict.fromkeys(test["command"] for test in self.tests))


@dataclass(frozen=True)
class StandProfile:
    path: Path
    name: str
    backend: str
    exe: Path | None
    cdb: Path | None
    helper: Path | None
    identity: Path | None
    base: Path
    user: str
    credential_source: str
    platform_version: str
    pinned: dict
    tool_hashes: dict
    deadlines_raw: dict
    scenario: Path | None
    import_protocol: Path | None
    screenshots: bool
    extra: dict = field(default_factory=dict)
    # The copy of the base for a changed configuration (task 021): its one path, registered in
    # 1C's list of bases, and the top-level subdirectories it leaves out.
    copy_path: Path | None = None
    copy_exclude: tuple = ()

    def public(self):
        """Platform and base identity for the report, without secrets or raw paths."""
        block = {"stand": self.name, "backend": self.backend,
                 "platform_version": self.platform_version,
                 "base": path_tag(self.base), "base_usage": "existing-direct-no-copy",
                 **({"copy": path_tag(self.copy_path)} if self.copy_path is not None else {}),
                 "user_present": bool(self.user), "credential_source": self.credential_source,
                 "pinned_hashes": dict(self.pinned), "screenshots_enabled": self.screenshots}
        for role, path in (("exe", self.exe), ("cdb", self.cdb),
                           ("helper", self.helper), ("identity", self.identity)):
            if path is not None:
                block.setdefault("tools", {})[role] = path_tag(path)
        return block


def load_project(path) -> ProjectProfile:
    data, path = _load_toml(path)
    version = data.get('schema_version')
    if type(version) is not int or version not in (SCHEMA_VERSION, PROJECT_SCHEMA_VERSION, FILE_FIXTURE_SCHEMA_VERSION, JSON_FILE_SCHEMA_VERSION):
        raise ConfigError(f"{path}: нужна schema_version = 1, 2, 3 или {JSON_FILE_SCHEMA_VERSION}")
    base_dir = path.parent
    project = _require(data, "project", str(path))
    build = _require(data, "build", str(path))
    analysis = data.get("analysis", {})
    platform = data.get("platform", {})
    parameters = platform.get("parameters", {})
    if not isinstance(parameters, dict) or not all(_parameter(value) for value in parameters.values()):
        raise ConfigError(f"{path}: [platform.parameters] допускает строки, числа, логические значения "
                          "и массивы из них или из таблиц таких значений")
    parameters, fixture_files = fixture_parameters(parameters, base_dir, version)
    parameters, declarations, json_files = json_inputs(parameters, platform.get('tests', []), base_dir, version)
    tests = []
    for index, item in enumerate(declarations):
        if not isinstance(item, dict) or "name" not in item or "expect" not in item:
            raise ConfigError(f"{path}: тест #{index} требует 'name' и 'expect'")
        if item["expect"] not in ("passed", "failed", "blocked"):
            raise ConfigError(f"{path}: тест '{item['name']}' имеет неизвестный expect")
        test = {"name": str(item["name"]), "expect": item["expect"],
                "command": str(item.get("command", item["name"])),
                "description": str(item.get("description", ""))}
        if "expect_value" in item:
            test["expect_value"] = str(item["expect_value"])
        if "expect_json" in item or "json_labels" in item:
            from .structured77 import validate
            if version < PROJECT_SCHEMA_VERSION:
                raise ConfigError(f"{path}: expect_json/json_labels требуют schema_version = {PROJECT_SCHEMA_VERSION}, чтобы старый harness не пропустил проверку")
            if "expect_json" not in item or "expect_value" in item or item['expect'] != 'passed':
                raise ConfigError(f"{path}: expect_json требует expect='passed', без expect_value; json_labels требует expect_json")
            try:
                validate(item['expect_json'], item.get('json_labels', {}))
            except (ValueError, UnicodeError) as error:
                raise ConfigError(f"{path}: тест '{test['name']}': {error}") from None
            test['expect_json'] = item['expect_json']
            if 'json_labels' in item:
                test['json_labels'] = dict(item['json_labels'])
        tests.append(test)
    visual = None
    if "visual" in data:
        from .visual77 import VisualError, parse_config
        try:
            visual = parse_config(data["visual"], base_dir)
        except VisualError as error:
            raise ConfigError(f"{path}: {error}") from None
    configuration = data.get("configuration")
    print_forms = ()
    if configuration is not None:
        if not isinstance(configuration, dict) or set(configuration) - {"modules", "keep_copy", "print_forms"}:
            raise ConfigError(f"{path}: [configuration] допускает modules, keep_copy и print_forms")
        if not isinstance(configuration.get("keep_copy", False), bool):
            raise ConfigError(f"{path}: configuration.keep_copy — логическое значение")
        if "print_forms" in configuration:
            from .print_forms77 import profile_forms
            try:
                print_forms = profile_forms(configuration["print_forms"], base_dir)
            except (OSError, ValueError) as error:
                raise ConfigError(f"{path}: configuration.print_forms: {error}") from error
        if not print_forms and "modules" not in configuration:
            raise ConfigError(f"{path}: [configuration] требует modules или непустой print_forms")
    return ProjectProfile(
        path=path, project_id=str(_require(project, "id", "project")),
        template=_resolve(base_dir, _require(build, "template", "build"), "build.template"),
        source=_resolve(base_dir, _require(build, "source", "build"), "build.source"),
        encoding=str(build.get("encoding", "auto")),
        legacy_normalize=bool(build.get("legacy_normalize", False)),
        globals=tuple(_resolve(base_dir, g, "analysis.globals") for g in analysis.get("globals", [])),
        allow=tuple(str(a) for a in analysis.get("allow", [])),
        strict=bool(analysis.get("strict", False)),
        tests=tuple(tests), deadlines_raw=dict(data.get("deadlines", {})), parameters=dict(parameters),
        form=_resolve(base_dir, build["form"], "build.form") if "form" in build else None, visual=visual,
        metadata=_resolve(base_dir, build["metadata"], "build.metadata") if "metadata" in build else None,
        configuration=(_resolve(base_dir, configuration["modules"], "configuration.modules")
                       if configuration and "modules" in configuration else None),
        keep_copy=bool((configuration or {}).get("keep_copy", False)), fixture_files=fixture_files, json_files=json_files,
        print_forms=print_forms)


def load_stand(path) -> StandProfile:
    data, path = _load_toml(path)
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(f"{path}: нужна schema_version = {SCHEMA_VERSION}")
    base_dir = path.parent
    stand = _require(data, "stand", str(path))
    backend = _require(stand, "backend", "stand")
    if backend not in BACKENDS:
        raise ConfigError(f"stand.backend должен быть одним из {BACKENDS}")
    paths = stand.get("paths", {})
    base_table = _require(stand, "base", "stand")
    if "password" in stand or "password" in base_table:
        raise ConfigError("stand: пароли не хранятся в профиле; используйте пустой пароль по разрешению владельца")

    def optional(role):
        return _resolve(base_dir, paths[role], f"stand.paths.{role}") if role in paths else None

    scenario = _resolve(base_dir, stand["scenario"], "stand.scenario") if "scenario" in stand else None
    import_protocol = (_resolve(base_dir, stand["import_protocol"], "stand.import_protocol")
                       if "import_protocol" in stand else None)
    if backend == "simulation" and scenario is None:
        raise ConfigError("stand.backend=simulation требует 'scenario'")
    if backend == "import" and import_protocol is None:
        raise ConfigError("stand.backend=import требует 'import_protocol'")
    exclude = base_table.get("copy_exclude", [])
    if not isinstance(exclude, list) or not all(
            isinstance(name, str) and name.strip(". ") and not any(c in name for c in '/\\:') for name in exclude):
        raise ConfigError("stand.base.copy_exclude — список имён подкаталогов базы верхнего уровня")
    extra = {k: v for k, v in stand.items() if k not in (
        "name", "backend", "paths", "base", "credential_source", "platform_version",
        "pinned", "tool_hashes", "scenario", "import_protocol", "screenshots")}
    if "launcher" in extra:
        extra["launcher"] = str(_resolve(base_dir, extra["launcher"], "stand.launcher"))
    if "runtime" in extra:
        from .native_runtime77 import ADAPTERS
        if backend != "native" or extra["runtime"] not in ADAPTERS:
            raise ConfigError("stand.runtime: для native допустимы headless и forms")
        if "launcher" in extra:
            raise ConfigError("stand: задайте только runtime или launcher")
    return StandProfile(
        path=path, name=str(_require(stand, "name", "stand")), backend=backend,
        exe=optional("exe"), cdb=optional("cdb"), helper=optional("helper"), identity=optional("identity"),
        base=_resolve(base_dir, _require(base_table, "path", "stand.base"), "stand.base.path"),
        user=str(base_table.get("user", "")),
        credential_source=str(stand.get("credential_source", "empty password authorized by owner; not stored")),
        platform_version=str(stand.get("platform_version", "")),
        pinned=dict(stand.get("pinned", {})), tool_hashes=dict(stand.get("tool_hashes", {})),
        deadlines_raw=dict(data.get("deadlines", {})), scenario=scenario, import_protocol=import_protocol,
        screenshots=bool(stand.get("screenshots", False)), copy_exclude=tuple(exclude),
        copy_path=(_resolve(base_dir, base_table["copy_path"], "stand.base.copy_path")
                   if "copy_path" in base_table else None),
        extra=extra)


def resolve_deadlines(project: ProjectProfile, stand: StandProfile, overrides=None) -> Deadlines:
    """Merge stand < project < CLI; every phase must be explicit (no 30/145 default)."""
    overrides = overrides or {}
    values, sources = {}, {}
    for phase, key in TIMEOUT_KEYS.items():
        if key in overrides and overrides[key] is not None:
            values[phase], sources[phase] = overrides[key], "cli"
        elif key in project.deadlines_raw:
            values[phase], sources[phase] = project.deadlines_raw[key], "project"
        elif key in stand.deadlines_raw:
            values[phase], sources[phase] = stand.deadlines_raw[key], "stand"
        else:
            raise ConfigError(
                f"срок '{key}' не задан (ни CLI, ни профиль проекта, ни стенд); "
                "умолчаний нет, прототипные 30/145 с не применяются")
    # Optional: extra open time used only after an interrupted session (task 007).
    reindex = 0.0
    for source, table in (("cli", overrides), ("project", project.deadlines_raw), ("stand", stand.deadlines_raw)):
        if table.get("reindex_timeout_s") is not None:
            reindex, sources["reindex"] = table["reindex_timeout_s"], source
            break
    return Deadlines.create(open_s=values["open"], calculation_s=values["calculation"],
                            cancel_s=values["cancel"], shutdown_s=values["shutdown"],
                            total_s=values["total"], sources=sources, reindex_s=reindex)
