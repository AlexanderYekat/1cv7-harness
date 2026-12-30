"""Owner-side launcher for a disposable offline project. Never an MCP tool."""

import argparse
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import sys
import tempfile
import zipfile

from . import project_status77 as paths


MAX_BYTES = 64 << 20


def stage(project, files, entry, destination, private):
    """Only owner-selected ordinary files, copied by value before the worker exists."""
    remaining = MAX_BYTES
    protected = set()
    for path in private:
        if not path.is_absolute() or path.anchor.startswith(("\\\\", "//")) or not path.is_file():
            raise ValueError
        protected.add(paths._file_id(path.stat()))
    if not protected:
        raise ValueError
    seen = set()
    with paths._project_root(project) as root:
        for name in files:
            relative = Path(name)
            if not relative.parts or PureWindowsPath(name).anchor or ".." in relative.parts:
                raise ValueError
            if relative in seen or len(seen) >= 256:
                raise ValueError
            seen.add(relative)
            source = root / relative
            if not source.is_file() or paths._file_id(source.stat()) in protected:
                raise ValueError
            data = root.inputs.read(source, limit=remaining + 1)
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            output = destination / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as stream:
                stream.write(data)
    if not seen or (entry is not None and (Path(entry) not in seen or Path(entry).suffix != ".py")):
        raise ValueError


def _runtime(target):
    """Private copy of CPython and the installed harness. No site packages or user hooks."""
    base = Path(sys.base_prefix)
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    for name in ("python.exe", version + ".dll", "python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        shutil.copyfile(base / name, target / name)
    for name in ("_asyncio", "_bz2", "_ctypes", "_decimal", "_elementtree", "_hashlib", "_lzma",
                 "_multiprocessing", "_overlapped", "_queue", "_socket", "_ssl", "_uuid",
                 "pyexpat", "select", "unicodedata"):
        shutil.copyfile(base / "DLLs" / (name + ".pyd"), target / (name + ".pyd"))
    for name in ("libcrypto-3.dll", "libffi-8.dll", "libssl-3.dll"):
        shutil.copyfile(base / "DLLs" / name, target / name)
    lib = base / "Lib"
    # Use CPython's Windows landmark so startup can find its prefix inside
    # the read-only runtime without probing an installation outside the copy.
    stdlib = version + ".zip"
    with zipfile.ZipFile(target / stdlib, "x") as archive:
        for module in sys.stdlib_module_names - {"sitecustomize", "usercustomize"}:
            source = lib / module
            if (source / "__init__.py").is_file():
                for path in source.rglob("*.py"):
                    archive.write(path, path.relative_to(lib))
            elif source.with_suffix(".py").is_file():
                archive.write(source.with_suffix(".py"), module + ".py")
    (target / (version + "._pth")).write_text(f"{stdlib}\n.\n", encoding="ascii")
    package = target / "harness77"
    package.mkdir()
    for source in Path(__file__).parent.iterdir():
        if source.suffix in (".py", ".json") and source.is_file():
            shutil.copyfile(source, package / source.name)


def _preflight(windows, sid, runtime, private):
    # Only this trusted code learns the paths. No contents, errors or exit details
    # cross the boundary. Run outside the writable worktree, before the worker.
    control = runtime.parent / "control"
    control.write_bytes(os.urandom(32))
    probe = runtime / "preflight.py"
    targets = [str(control), *map(str, private)]
    probe.write_text(
        "from harness77.agent_windows77 import check_token\n"
        "check_token()\n"
        f"for path in {targets!r}:\n"
        "    try:\n"
        "        with open(path, 'rb'):\n"
        "            raise SystemExit(1)\n"
        "    except PermissionError:\n"
        "        pass\n", encoding="utf-8")
    if windows.run(sid, runtime, runtime, probe.name, 15):
        raise PermissionError
    probe.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 agent", allow_abbrev=False,
                                     description="Одноразовая копия проекта в Windows AppContainer")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--file", action="append", required=True, help="Разрешённый файл относительно проекта")
    parser.add_argument("--private", action="append", type=Path, required=True,
                        help="Абсолютный путь к закрытому контрольному файлу владельца. Можно повторять")
    parser.add_argument("--entry", help="Разрешённый скрипт Python. По умолчанию запустить автономный MCP на stdio")
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args(argv)
    phase = "platform"
    try:
        if sys.platform != "win32" or not 1 <= args.timeout <= 3600:
            raise ValueError
        from . import agent_windows77 as windows
        with tempfile.TemporaryDirectory(prefix="h77-") as tmp:
            runtime, work = Path(tmp) / "runtime", Path(tmp) / "work"
            runtime.mkdir()
            work.mkdir()
            phase = "inputs"
            stage(args.project.absolute(), args.file, args.entry, work, args.private)
            phase = "runtime"
            _runtime(runtime)
            phase = "isolation"
            with windows.profile(runtime, work) as sid:
                phase = "preflight"
                _preflight(windows, sid, runtime, args.private)
                phase = "worker"
                result = windows.run(sid, runtime, work, args.entry, args.timeout)
                phase = "cleanup"
        return result
    except Exception as error:
        print(json.dumps({"status": "blocked", "stage": phase,
                          "code": "timeout" if isinstance(error, TimeoutError) else "unavailable"}),
              file=sys.stderr)
        return 2
