"""Read the current project's declarations for MCP, without probing the stand."""

import builtins
import codecs
from contextlib import ExitStack, contextmanager
import errno
import io
import ntpath
import os
from pathlib import PurePath, PureWindowsPath
import re
import stat
import tomllib
from types import FunctionType, SimpleNamespace

from . import __version__, config77, suite77
from .local_launcher77 import Local
from .structured77 import MAX_BYTES

# config77 imports these validators only for certain profiles. Load them and
# the codecs used by Windows paths, ERT and fixtures at server startup, so a
# first read never asks the import machinery to write bytecode.
from . import native_runtime77, visual77
from .print_forms77 import PrintForm, profile_forms

codecs.lookup("utf-16-le")
codecs.lookup("cp1251")
# Python 3.15 defers loading TOML number parsing until the first numeric
# value. Trigger it at server startup, before a read-only status request.
tomllib.loads("schema_version = 1")


BINDING_SETS = ({"lint"}, {"project", "stand"}, {"suite", "stand"}, {"project", "suite", "stand"})
MODES = ("lint", "run", "suite", *config77.BACKENDS)
REASONS = {
    "status_unavailable": "Сервер не смог завершить проверку статуса. Повторите запрос.",
    "invalid_arguments": "Статус текущего проекта не принимает аргументов.",
    "disabled": "Нет разрешающего маркера проекта.",
    "foreign_activation": "Подключение сервера не принадлежит текущему проекту.",
    "unsafe_path": "Используйте файлы внутри проекта. Исключите ссылки, специальные имена и маркер разрешения.",
    "input_changed": "Не удалось подтвердить согласованность файлов проекта. Повторите запрос после обновления.",
    "base_input": "Вход проекта находится в объявленном каталоге базы или копии. Вынесите его из этих каталогов.",
    "base_path_invalid": "Укажите локальные пути базы и копии без специальных имён, абсолютные или от профиля стенда.",
    "copy_path_overlap": "Каталоги базы и копии должны различаться и не вкладываться друг в друга.",
    "config_missing": "Нет файла локального подключения проекта.",
    "config_invalid": "Некорректное подключение. Проверьте формат файла, версию и запись SHA-256.",
    "version_mismatch": "Версия сервера отличается от закреплённой в проекте.",
    "bindings_invalid": "Укажите непустые пути к файлу lint либо к стенду с проектом или набором сценариев.",
    "lint_missing": "Привязанный файл для статического анализа недоступен.",
    "project_missing": "Привязанный профиль проекта недоступен.",
    "suite_missing": "Привязанный профиль набора сценариев недоступен.",
    "stand_missing": "Привязанный профиль стенда недоступен.",
    "stand_invalid": "Некорректный профиль стенда. Проверьте backend и обязательные поля.",
    "project_invalid": "Некорректный профиль проекта или его файловые входы.",
    "suite_invalid": "Некорректный набор сценариев или его ссылки на проекты.",
    "scenario_missing": "Не найден сценарий имитации.",
    "protocol_missing": "Не найден сохранённый протокол для импорта.",
    "native_incomplete": "Для нативного режима нужны exe и launcher или runtime.",
    "runtime_requires_copy": "Для штатного runtime укажите stand.base.copy_path и в каждом проекте "
                             "configuration.modules или configuration.print_forms.",
    "copy_not_configured": "Проект использует копию базы. Укажите stand.base.copy_path в профиле стенда.",
    "suite_keep_copy": "Для каждого сценария набора отключите сохранение копии (configuration.keep_copy=false).",
    "lint_unbound": "Отдельный файл для lint не привязан.",
    "project_unbound": "Для run не привязан профиль проекта.",
    "suite_unbound": "Для suite не привязан набор сценариев.",
    "stand_unbound": "Подключён только статический анализ без стенда.",
    "other_backend": "В профиле стенда выбран другой backend.",
}


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


_TEXT = {"type": ["string", "null"]}
_CODE = {"enum": [None, *REASONS]}
_MODE = _object({
    "available": {"type": "boolean", "description": "Режим настроен. Запуск и платформа не проверялись."},
    "code": _CODE, "reason": _TEXT,
})
OUTPUT_SCHEMA = _object({
    "tool": {"const": "project-status"},
    "status": {"enum": ["configured", "disabled", "blocked"]},
    "code": _CODE, "reason": _TEXT,
    "harness77_version": {"type": "string", "description": "Версия работающего сервера harness77"},
    "pinned_version": {**_TEXT, "description": "Версия harness77 из локального подключения"},
    "mcp_version": {"type": "string", "description": "Согласованная версия протокола MCP"},
    "platform_version": {**_TEXT, "description": "Версия платформы, объявленная в профиле стенда"},
    "backend": {"enum": [None, *config77.BACKENDS]},
    "modes": _object({name: _MODE for name in MODES}),
    "launch_performed": {"const": False},
    "platform_checked": {"const": False},
})


class _UnsafePath(Exception):
    """Kept distinct from the input errors caught by the profile loaders."""


class ConnectionBlocked(Exception):
    """Public denial carrying only an allowlisted reason and a validated pin."""

    def __init__(self, code, pinned=None):
        super().__init__(code)
        self.code = code
        self.pinned = pinned


def _check_name(part):
    reserved = ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved()
    if reserved or part.endswith((" ", ".")) or re.search(r'[\\<>:"|?*\x00-\x1f]', part):
        raise _UnsafePath
    if (os.name == "nt" and len(part.partition(".")[0]) <= 8
            and re.fullmatch(r"[^ .]+~[0-9]+(?:\.[^ .]{1,3})?", part)):
        # An 8.3 alias cannot be expanded without querying the directory.
        raise _UnsafePath


def _check_entry(info):
    if (stat.S_ISLNK(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or
            (not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise _UnsafePath
    return info


if os.name == "nt":
    import _winapi
    import ctypes as C
    from ctypes import wintypes as W
    import msvcrt

    # CreateFileW doesn't support a parent handle. Use it only for the drive
    # root, then NtOpenFile with a single component relative to a pinned parent.
    class _UnicodeString(C.Structure):
        _fields_ = [("Length", W.USHORT), ("MaximumLength", W.USHORT), ("Buffer", W.LPWSTR)]

    class _ObjectAttributes(C.Structure):
        _fields_ = [("Length", W.ULONG), ("RootDirectory", W.HANDLE),
                    ("ObjectName", C.POINTER(_UnicodeString)), ("Attributes", W.ULONG),
                    ("SecurityDescriptor", W.LPVOID), ("SecurityQualityOfService", W.LPVOID)]

    _nt = C.WinDLL("ntdll")
    _nt.NtOpenFile.argtypes = [C.POINTER(W.HANDLE), W.ULONG, C.POINTER(_ObjectAttributes),
                               W.LPVOID, W.ULONG, W.ULONG]
    _nt.NtOpenFile.restype = W.LONG
    _nt.RtlNtStatusToDosError.argtypes = [W.LONG]
    _nt.RtlNtStatusToDosError.restype = W.ULONG

    def _ordinal_equal(left, right):
        # Windows compares names without expanding a letter such as ß to SS.
        if left == right:
            return True
        result = C.windll.kernel32.CompareStringOrdinal(left, -1, right, -1, True)
        if not result:
            raise ConnectionBlocked("input_changed")
        return result == 2  # CSTR_EQUAL

    def _open_fd(parent, name, *, read=False):
        access = 0x100080 | int(read)  # SYNCHRONIZE | FILE_READ_ATTRIBUTES [| FILE_READ_DATA]
        if parent is None:
            if C.windll.kernel32.GetDriveTypeW(name) not in (2, 3, 6):  # removable, fixed, RAM
                raise _UnsafePath
            # OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT
            handle = _winapi.CreateFile(name, access, 7, 0, 3, 0x02200000, 0)
        else:
            length = len(name.encode("utf-16-le"))
            if not 0 < length < 65534:
                raise _UnsafePath
            entry = _UnicodeString(length, length + 2, name)
            attrs = _ObjectAttributes(C.sizeof(_ObjectAttributes), msvcrt.get_osfhandle(parent),
                                      C.pointer(entry), 0x1040)  # OBJ_DONT_REPARSE | OBJ_CASE_INSENSITIVE
            opened = W.HANDLE()
            io_status = (C.c_void_p * 2)()
            # FILE_OPEN_REPARSE_POINT | FILE_SYNCHRONOUS_IO_NONALERT
            status = _nt.NtOpenFile(C.byref(opened), access, C.byref(attrs), io_status, 7, 0x200020)
            if status < 0:
                if status & 0xffffffff in (0xC000050B, 0x8000002D):  # reparse point / symlink
                    raise _UnsafePath
                raise C.WinError(_nt.RtlNtStatusToDosError(status))
            handle = opened.value
        try:
            return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise

    def _info(parent, name):
        fd = _open_fd(parent, name)
        try:
            return _check_entry(os.fstat(fd))
        finally:
            os.close(fd)

    def _case_sensitive(fd):
        # FILE_CASE_SENSITIVE_INFO applies to the names in this directory.
        flags = W.DWORD()
        if not C.windll.kernel32.GetFileInformationByHandleEx(
                W.HANDLE(msvcrt.get_osfhandle(fd)), 23, C.byref(flags), C.sizeof(flags)):
            raise ConnectionBlocked("input_changed")
        return bool(flags.value & 1)

else:
    def _open_fd(parent, name, *, read=False):
        flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_NONBLOCK if read else os.O_DIRECTORY)
        try:
            return os.open(name, flags, dir_fd=parent)
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR):
                raise _UnsafePath from None
            raise

    def _info(parent, name):
        return _check_entry(os.stat(name, dir_fd=parent, follow_symlinks=False))


@contextmanager
def _directory(parent, parts):
    """Walk from a verified descriptor. Never reopen a parent by absolute name."""
    with ExitStack() as stack:
        for part in parts:
            if parent is not None:
                _check_name(part)
            parent = _open_fd(parent, part)
            stack.callback(os.close, parent)
            if not stat.S_ISDIR(_check_entry(os.fstat(parent)).st_mode):
                raise _UnsafePath
        yield parent


def _declared_directory(path, value):
    """Compare stand declarations lexically. Neither directory may be probed."""
    windows = PureWindowsPath(value)
    if windows.drive:
        # Retain absolute Windows declarations on a non-Windows MCP host too.
        # PureWindowsPath also accepts e.g. *:/ as an absolute anchor.
        if not re.fullmatch(r"[a-zA-Z]:", windows.drive):
            raise ConnectionBlocked("base_path_invalid")
        path = windows
    if not path.is_absolute() or path.anchor.startswith(("\\\\", "//")):
        raise ConnectionBlocked("base_path_invalid")
    parts = [path.anchor]
    for part in path.parts[1:]:
        if part == "..":
            if len(parts) > 1:
                parts.pop()
        else:
            try:
                _check_name(part)
            except _UnsafePath:
                raise ConnectionBlocked("base_path_invalid") from None
            parts.append(part)
    return type(path)(*parts)


def _inside(path, directory):
    if os.name != "nt":
        return path.is_relative_to(directory)
    return len(path.parts) >= len(directory.parts) and all(
        _ordinal_equal(left, right) for left, right in zip(path.parts, directory.parts))


class _InputPath(type(PurePath())):
    """Pure path arithmetic plus only the read operations used by the loaders.

    Each request binds its own root and descriptor. The core can resolve paths
    or check for existence, but even a later open must walk from that descriptor
    without following links and validate the very handle supplying the bytes.
    """

    def _relative_parts(self):
        depth = len(self.root_parts)
        # WindowsPath equality folds case even on case-sensitive directories.
        if self.parts[:depth] != self.root_parts:
            raise _UnsafePath
        parts = []
        for part in self.parts[depth:]:
            if part == "..":
                if not parts:
                    raise _UnsafePath
                # Do not silently normalize away a junction before "..".
                type(self)(*self.root_parts, *parts).exists()
                parts.pop()
            else:
                _check_name(part)
                parts.append(part)
        self.inputs.check(self.root_parts + tuple(parts))
        return parts

    def stat(self):
        parts = self._relative_parts()
        if not parts:
            return os.fstat(self.root_fd)
        name = self.root_parts + tuple(parts)
        try:
            with _directory(self.root_fd, parts[:-1]) as parent:
                info = _info(parent, parts[-1])
        except FileNotFoundError:
            if name in self.inputs.names:
                raise ConnectionBlocked("input_changed") from None
            raise
        # Return live metadata for config77's fixture refresh checks.
        if stat.S_ISREG(info.st_mode):
            self.inputs.observe(type(self)(*name), info)
        return info

    def exists(self):
        try:
            self.stat()
            return True
        except FileNotFoundError:
            return False

    def is_file(self):
        try:
            return stat.S_ISREG(self.stat().st_mode)
        except FileNotFoundError:
            return False

    def resolve(self, strict=False):
        path = type(self)(*self.root_parts, *self._relative_parts())
        if not path.exists() and strict:
            raise FileNotFoundError
        return path

    def absolute(self):
        return self.resolve()

    def open(self, mode="rb", *, encoding=None):
        parts = self._relative_parts()
        if not parts or mode not in ("r", "rb"):
            raise _UnsafePath
        with _directory(self.root_fd, parts[:-1]) as parent:
            fd = _open_fd(parent, parts[-1], read=True)
        try:
            info = _check_entry(os.fstat(fd))
            if not stat.S_ISREG(info.st_mode):
                raise _UnsafePath
            # Check the actual handle too, even for core loaders using open()
            # directly. An input can be replaced between stat and open.
            self.inputs.observe(type(self)(*self.root_parts, *parts), info)
            return os.fdopen(fd, mode, encoding=encoding)
        except BaseException:
            os.close(fd)
            raise

    def read_text(self, *, encoding):
        return self.read_bytes().decode(encoding)

    def read_bytes(self):
        return self.inputs.read(self)


@contextmanager
def _project_root(root):
    if not root.is_absolute() or root.anchor.startswith(("\\\\", "//")) or ".." in root.parts:
        raise _UnsafePath
    components = root.parts
    if os.name == "nt" and root == type(root)(os.getcwd()):
        # In the disposable AppContainer we can open the supplied working
        # directory but cannot enumerate or read its parents. The owner created
        # this directory, and the kernel pins it as the current directory.
        in_container = W.DWORD()
        length = W.DWORD()
        if (C.windll.advapi32.GetTokenInformation(W.HANDLE(-4), 29, C.byref(in_container),
                                                  4, C.byref(length)) and in_container.value):
            components = (str(root) + "\\",)
    with _directory(None, components) as descriptor:
        class Input(_InputPath):
            root_parts = root.parts
            root_fd = descriptor
            inputs = _Inputs()

        yield Input(root)


def _bind(function, **overrides):
    """Give a path-only core loader a private, request-local namespace.

    No monkey-patching: CLI workers and other servers keep the original
    pathlib, imports and loader functions throughout the call.
    """
    return FunctionType(function.__code__, {**function.__globals__, **overrides},
                        function.__name__, function.__defaults__, function.__closure__)


def _project(snapshot):
    data, path = snapshot
    directory = path.parent
    Input = type(path)
    resolve = _bind(config77._resolve, Path=Input)
    # Check declarations even if their schema version would reject them before
    # reading the input. Keep the parsed snapshot unchanged for other roles.
    platform = data.get("platform", {})
    parameters = platform.get("parameters", {})
    for key in ("fixture_setup_file", "fixture_verify_file", "steps_file"):
        if key in parameters:
            resolve(directory, parameters[key], key).resolve()
    for test in platform.get("tests", []):
        if "expect_json_file" in test:
            resolve(directory, test["expect_json_file"], "expect_json_file").resolve()
    for form in data.get("configuration", {}).get("print_forms", []):
        resolve(directory, form["ert"], "ert").resolve()

    # _fixture_state also checks for a refresh lock via os.path.lexists.
    # Use the same no-follow metadata reader for those implicit lookups.
    safe_os = SimpleNamespace(path=SimpleNamespace(lexists=Input.exists))
    state = _bind(config77._fixture_state, os=safe_os)
    fixtures = _bind(config77.fixture_parameters, _resolve=resolve, _fixture_state=state)

    class JsonInput(Input):
        def open(self, mode="rb"):
            # Preserve the core's bounded read even on the first use of a file.
            if mode != "rb":
                raise _UnsafePath
            return io.BytesIO(self.inputs.read(Input(self), limit=MAX_BYTES + 1))

    def json_path(*args):
        return JsonInput(resolve(*args))

    json_inputs = _bind(config77.json_inputs, _resolve=json_path)

    # load_project imports the ERT validator locally. Preserve its checks,
    # including the container parser, but keep Path(source) in the same tree.
    def import_module(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and name == "print_forms77":
            class Form(PrintForm):
                load = classmethod(_bind(PrintForm.load.__func__, Path=Input))

            return SimpleNamespace(profile_forms=_bind(profile_forms, PrintForm=Form))
        return __import__(name, globals, locals, fromlist, level)

    load = _bind(config77.load_project, _load_toml=lambda parsed: parsed, _resolve=resolve,
                 fixture_parameters=fixtures, json_inputs=json_inputs,
                 __builtins__={**vars(builtins), "__import__": import_module})
    project = load(snapshot)
    for declared in (project.source, project.template, project.form, project.metadata, *project.globals,
                     project.configuration, project.visual.baselines if project.visual else None):
        if declared is not None:
            Input(declared).resolve()
    return project


def _suite_projects(snapshot):
    # load_suite calls resolve() for sources, even though it doesn't open them.
    resolve = _bind(config77._resolve, Path=type(snapshot[1]))
    load = _bind(suite77.load_suite, _load_toml=lambda parsed: parsed, _resolve=resolve)
    return [row.project.resolve() for row in load(snapshot).scenarios]


def _file_id(info):
    return info.st_dev, info.st_ino


def _same_spelling(first, path):
    """For a case collision, consult the parent, never a replacement leaf."""
    if os.name != "nt":
        return first == path.parts
    depth = len(path.root_parts)
    for index in range(depth, len(path.parts)):
        if first[index] != path.parts[index]:
            if not _ordinal_equal(first[index], path.parts[index]):
                return False
            with _directory(path.root_fd, path.parts[depth:index]) as parent:
                if _case_sensitive(parent):
                    return False
    return True


class _Inputs:
    """One request's protected directories, immutable name bindings and bytes."""

    def __init__(self):
        self.excluded = ()
        self.marker_id = None
        self.names = {}
        self.spellings = {}
        self.identities = set()
        self.content = {}
        self.parsed = {}

    def reserve_marker(self, marker):
        # The permission checks have already observed this regular file.
        # Exclude its identity, including Windows aliases, in every input role.
        self.marker_id = self.names[marker.parts]

    def protect(self, stand, declarations):
        self.excluded = (_declared_directory(stand.base, declarations["path"]),)
        if stand.copy_path is not None:
            self.excluded += (_declared_directory(stand.copy_path, declarations["copy_path"]),)
        # Only the marker, Local and the stand itself precede this declaration.
        for name in self.names:
            self.check(name)

    def check(self, parts):
        path = PurePath(*parts)
        if any(_inside(path, directory) for directory in self.excluded):
            raise ConnectionBlocked("base_input")

    def copy_overlaps(self):
        if len(self.excluded) < 2:
            return False
        base, copy = self.excluded
        return _inside(base, copy) or _inside(copy, base)

    def observe(self, path, info):
        name = path.parts
        actual = _file_id(info)
        if actual == self.marker_id:
            raise _UnsafePath
        if name not in self.names:
            # Case variants must have the same UTF-16 component lengths.
            # Only _same_spelling can establish that two names are aliases.
            key = tuple(len(part.encode("utf-16-le")) for part in name) if os.name == "nt" else name
            group = self.spellings.setdefault(key, [])
            for first in group:
                if _same_spelling(first, path):
                    self.names[name] = self.names[first]
                    break
            else:
                # Hard links are forbidden. Seeing a known ID at an unrelated
                # name indicates a move or reuse, never a new alias.
                if actual in self.identities:
                    raise ConnectionBlocked("input_changed")
                self.identities.add(actual)
                self.names[name] = actual
                group.append(name)
        original = self.names[name]
        if actual != original and (original not in self.content or actual in self.identities):
            raise ConnectionBlocked("input_changed")

    def read(self, path, *, limit=-1):
        path = path.resolve(strict=True)
        key = self.names[path.parts]
        if key not in self.content:
            try:
                with path.open("rb") as stream:
                    before = _check_entry(os.fstat(stream.fileno()))
                    if _file_id(before) != key:
                        raise ConnectionBlocked("input_changed")
                    raw = stream.read(limit)
                    after = _check_entry(os.fstat(stream.fileno()))
                    expected = before.st_size if limit < 0 else min(before.st_size, limit)
                    if (len(raw) != expected or before.st_size != after.st_size
                            or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
                        raise ConnectionBlocked("input_changed")
            except FileNotFoundError:
                raise ConnectionBlocked("input_changed") from None
            # A truncated JSON read always fails validation. Never reuse its prefix.
            if limit < 0 or len(raw) < limit:
                self.content[key] = raw
            return raw
        return self.content[key]

    def profile(self, path):
        key = self.names[path.parts]
        if key not in self.parsed:
            self.parsed[key] = tomllib.load(io.BytesIO(self.read(path)))
        return self.parsed[key], path

    def projects(self, scenarios, direct):
        # A shared project is checked once, with the stricter suite rules.
        selected = {}
        for path in scenarios:
            if not path.is_file():
                raise ConnectionBlocked("suite_invalid")
            selected[self.names[path.parts]] = (path, True)
        if direct is not None:
            selected.setdefault(self.names[direct.parts], (direct, False))
        for path, in_suite in selected.values():
            yield _project(self.profile(path)), in_suite


def _modes(bindings, backend, error):
    def mode(code):
        code = error or code
        return {"available": code is None, "code": code, "reason": REASONS.get(code)}

    modes = {
        "lint": mode(None if "lint" in bindings else "lint_unbound"),
        "run": mode(None if "project" in bindings else "project_unbound"),
        "suite": mode(None if "suite" in bindings else "suite_unbound"),
    }
    other = "other_backend" if backend else "stand_unbound"
    for name in config77.BACKENDS:
        modes[name] = mode(None if name == backend else other)
    return modes


def _connection(project_root, activation, *, valid_arguments=True, needed=None):
    # The server root is authoritative. Resolving the activation with ordinary
    # Path first could move both Local.root and its permission check elsewhere.
    if not (project_root / "harness77.txt").is_file():
        raise ConnectionBlocked("disabled")
    if not valid_arguments:
        raise ConnectionBlocked("invalid_arguments")
    config = project_root / ".harness77" / "config.json"
    if activation and (project_root / activation).parts != config.parts:
        raise ConnectionBlocked("foreign_activation")
    if not config.is_file():
        raise ConnectionBlocked("config_missing")

    class ProjectLocal(Local):
        __init__ = _bind(Local.__init__, Path=type(project_root))

    local = ProjectLocal(config)
    if not local.enabled():
        raise ConnectionBlocked("disabled")
    project_root.inputs.reserve_marker(local.marker)
    data = local.load()
    pinned = data["version"]
    if pinned != __version__:
        raise ConnectionBlocked("version_mismatch", pinned)

    # Local.bindings also resolves the machine's base path, which neither
    # status nor the server's argument substitution needs to access.
    roles = data.get("bindings")
    if not isinstance(roles, dict) or roles.keys() not in BINDING_SETS:
        raise ConnectionBlocked("bindings_invalid", pinned)
    # Status describes the whole connection. CLI defaults use just the
    # omitted roles, without inspecting an overridden binding's value.
    values = roles.values() if needed is None else (roles[key] for key in needed if key in roles)
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise ConnectionBlocked("bindings_invalid", pinned)
    return pinned, local


def _bound_file(local, role):
    pinned = local.data["version"]
    try:
        value = local.data["bindings"][role]
        # Only the stand can tell us which directories to exclude. Before
        # reading it, allow ".." only to leave the already verified Local home.
        if role == "stand" and ".." in PurePath(value).parts[1:]:
            raise _UnsafePath
        path = local.path(value)
        if path.is_file():
            return path
    except _UnsafePath:
        raise ConnectionBlocked("unsafe_path", pinned) from None
    except OSError:
        pass
    raise ConnectionBlocked(role + "_missing", pinned)


def launcher_defaults(root, activation, keys):
    """Recheck the live connection before every launcher CLI call."""
    failure = "config_invalid"
    try:
        with _project_root(root) as project_root:
            _, local = _connection(project_root, activation, needed=keys)
            bindings = {role: _bound_file(local, role) for role in keys if role in local.data["bindings"]}
            if "stand" in bindings:
                # Keep Local.bindings' initial TOML check. Full validation
                # belongs to the CLI and must not run for unrelated tools.
                failure = "stand_invalid"
                load = _bind(config77._load_toml, Path=type(project_root))
                data, _ = load(bindings["stand"])
                base = data["stand"].get("base", {}).get("path")
                if base and not isinstance(base, str):
                    raise ConnectionBlocked(failure)
            return {role: str(path) for role, path in bindings.items()}
    except ConnectionBlocked:
        raise
    except _UnsafePath:
        raise ConnectionBlocked("unsafe_path") from None
    except Exception:
        raise ConnectionBlocked(failure) from None


def status_result(protocol_version, code, *, pinned=None, backend=None, platform_version=None, bindings=()):
    """Use the same closed schema for successful reads and safe failures."""
    return {
        "tool": "project-status",
        "status": "disabled" if code == "disabled" else "blocked" if code else "configured",
        "code": code, "reason": REASONS.get(code),
        "harness77_version": __version__, "pinned_version": pinned, "mcp_version": protocol_version,
        "platform_version": platform_version, "backend": backend,
        "modes": _modes(bindings, backend, code),
        "launch_performed": False, "platform_checked": False,
    }


def read_status(root, activation, protocol_version, *, valid_arguments):
    """Return only allowlisted fields and diagnostics, including on loader errors."""
    pinned = backend = platform_version = None
    bindings = {}

    def result(code=None):
        return status_result(protocol_version, code, pinned=pinned, backend=backend,
                             platform_version=platform_version, bindings=bindings)

    failure = "config_invalid"
    try:
        with _project_root(root) as project_root:
            pinned, local = _connection(project_root, activation, valid_arguments=valid_arguments)
            roles = local.data["bindings"]
            if "lint" in roles:
                bindings["lint"] = _bound_file(local, "lint")
                return result()

            Input = type(project_root)
            inputs = project_root.inputs
            failure = "stand_invalid"
            bindings["stand"] = _bound_file(local, "stand")
            load_stand = _bind(config77.load_stand, _load_toml=lambda parsed: parsed)
            snapshot = inputs.profile(bindings["stand"])
            stand = load_stand(snapshot)
            backend = stand.backend
            if re.fullmatch(r"(?:sim-)?7\.70?(?:\.[0-9]{1,4}){0,2}|simulation", stand.platform_version):
                platform_version = stand.platform_version
            # Local.path resolves immediately. Defer even metadata lookups
            # for all other bindings until both exclusions are in force.
            inputs.protect(stand, snapshot[0]["stand"]["base"])
            for role in ("project", "suite"):
                if role in roles:
                    bindings[role] = _bound_file(local, role)
            if backend == "simulation" and not Input(stand.scenario).is_file():
                return result("scenario_missing")
            if backend == "import" and not Input(stand.import_protocol).is_file():
                return result("protocol_missing")
            if backend == "native" and (not stand.exe or not ("launcher" in stand.extra or "runtime" in stand.extra)):
                return result("native_incomplete")
            runtime = "runtime" in stand.extra
            if runtime and stand.copy_path is None:
                return result("runtime_requires_copy")

            scenarios = []
            if "suite" in bindings:
                failure = "suite_invalid"
                scenarios = _suite_projects(inputs.profile(bindings["suite"]))
            failure = "project_invalid"
            for project, in_suite in inputs.projects(scenarios, bindings.get("project")):
                if in_suite and project.keep_copy:
                    return result("suite_keep_copy")
                if runtime and not project.uses_base_copy:
                    return result("runtime_requires_copy")
                if project.uses_base_copy and stand.copy_path is None:
                    return result("copy_not_configured")
                if project.uses_base_copy and inputs.copy_overlaps():
                    return result("copy_path_overlap")
            return result()
    except ConnectionBlocked as error:
        pinned = error.pinned or pinned
        return result(error.code)
    except _UnsafePath:
        return result("unsafe_path")
    except Exception:
        # Loader exceptions can contain arbitrary paths, credentials or source.
        return result(failure)
