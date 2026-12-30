"""Build a self-contained local developer kit, with no dependency downloads."""

import argparse
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
KIT = ROOT / "integrations/developer-kit"
sys.path[:0] = [str(KIT), str(ROOT / "src"), str(ROOT / "tests")]

import kit
from harness77 import __version__, form77
from test_context77 import marking


def wheel(source):
    # Neither the checkout's build/ and egg-info nor unlisted source files travel into this build.
    packages = KIT.joinpath("core-files.txt").read_text("utf-8").splitlines()
    native = json.loads((ROOT / "src/harness77/native_catalog77.json").read_bytes())["files"]
    inputs = {"harness77/" + n: "src/harness77/" + n for n in packages}
    inputs.update({"harness77/_native/" + n: "research/" + n for n in native})
    for name in (*inputs.values(), "setup.py", "pyproject.toml", "README.md", "MANIFEST.in", "requirements-build.txt"):
        path = ROOT / name
        kit.require(path.resolve(strict=True) == path and ".." not in path.parts and path.is_relative_to(ROOT),
                    "Некорректный путь сборки")
        target = source / name
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_bytes(path.read_bytes())
    settings = tomllib.loads((source / "pyproject.toml").read_text("utf-8"))
    kit.require(settings["project"]["version"] == __version__ == kit.CORE, "Обновите совместимую пару версий")
    command = ("import importlib.metadata as m; from setuptools.build_meta import build_wheel; "
               "import sys; sys.exit(2) if 'setuptools=='+m.version('setuptools') != sys.argv[1] else build_wheel('dist')")
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", command, *settings["build-system"]["requires"]],
                          cwd=source, env=dict(os.environ, SOURCE_DATE_EPOCH="1704067200"),
                          capture_output=True, timeout=240)
    kit.require(proc.returncode == 0, "Проверьте requirements-build.txt. " + proc.stderr.decode(errors="replace")[-800:])
    data = (source / "dist" / kit.WHEEL).read_bytes()
    dist_info = {f"harness77-{kit.CORE}.dist-info/" + name
                 for name in ("METADATA", "WHEEL", "RECORD", "entry_points.txt", "top_level.txt")}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = sorted(archive.namelist())
        kit.require(names == sorted({*inputs, *dist_info, "harness77/_native/manifest.json"}),
                    "Состав wheel расходится со списком разрешённых файлов")
        for member, path in inputs.items():
            kit.require(archive.read(member) == (source / path).read_bytes(), "Изменён файл " + member)
        manifest = json.loads(archive.read("harness77/_native/manifest.json"))
        kit.require(manifest["runtime_version"] == kit.CORE and manifest["files"] ==
                    {n: kit.sha(archive.read("harness77/_native/" + n)) for n in native}, "Неверный runtime")
    return data, names


def build(output):
    with tempfile.TemporaryDirectory(prefix="devkit77-") as work:
        temp = Path(work).resolve()
        raw, names = wheel(temp / "source")
        # A miniature container built exclusively from the same synthetic inputs as the context tests.
        sample = marking(temp)
        form = ROOT / "examples/full-cycle/form.ert"
        kit.require(kit.sha(form.read_bytes()) == "b16526e5fc3c2f3c54084637f8c33d56d1ec1d0a8ff16ead7eed9c297ab45804",
                    "Ожидается синтетический шаблон full-cycle")
        dialog = temp / "compare-form.json"
        form77.extract(form, dialog)
        entries = {"__main__.py": (KIT / "kit.py").read_bytes(), "README.md": (KIT / "README.md").read_bytes(),
                   kit.WHEEL: raw, "demo/receipt.MD": sample.read_bytes(),
                   "demo/compare-form.json": dialog.read_bytes(),
                   "demo/compare.1s": (KIT / "compare.1s").read_bytes()}
        for name in kit.MARKET_FILES:
            entries[name] = (ROOT / "integrations/codex" / name.removeprefix("marketplace/")).read_bytes()
        manifest = {"schema_version": 1, "core": kit.CORE, "plugin": kit.PLUGIN, "wheel_members": names,
                    "files": {name: kit.sha(data) for name, data in entries.items()}}
        entries["manifest.json"] = json.dumps(manifest, sort_keys=True, indent=2).encode()
        package = temp / "kit.zip"
        with zipfile.ZipFile(package, "x") as archive:
            for name in sorted(entries):
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                archive.writestr(info, entries[name], compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(package) as archive:
            kit.verify(archive)
        data = package.read_bytes()
        output.parent.mkdir(parents=True, exist_ok=True)
        with output.open("xb") as out:
            out.write(data)
    return {"status": "passed", "archive": str(output), "sha256": kit.sha(data),
            "members": len(entries), "wheel_members": len(names), "wheel_sha256": kit.sha(raw),
            "demo_sha256": kit.sha(entries["demo/receipt.MD"])}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.output), ensure_ascii=False, indent=2))
