"""Prepare a self-contained project for cases 167 and 132. No platform launch."""

import argparse
import json
from pathlib import Path
import re
import shutil
import tomllib


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def scenario(case):
    source = (HERE.parent / "document-form-cycle/scenario.toml").read_text(encoding="utf-8")
    if case == "same-total":
        # The form and independent reader agree on 5 * 6. The total stays 70.
        for before, after in (("Стоимость = 10;", "Стоимость = 6;"),
                              ("Сумма = 10;", "Сумма = 6;"),
                              ('text = "3"', 'text = "5"'),
                              ('text = "10"', 'text = "6"'),
                              ("3:10:30;", "5:6:30;"), ("43>40:3:30;", "43>40:5:30;")):
            if before not in source:
                raise ValueError("Проверьте исходную версию сценария 033")
            source = source.replace(before, after)
    if case == "day-boundary":
        reader = (HERE / "day-boundary.1s").read_text(encoding="utf-8")
        source = re.sub(r"(?s)fixture_verify = '''.*?'''", lambda _: f"fixture_verify = '''\n{reader}'''", source)
        source = source[:source.index('name = "persisted-document-and-entries"')] + (
            'name = "last-day-inclusive"\ncommand = "verify"\nexpect = "passed"\n'
            'expect_value = "30|40"\n')
    return source


def prepare(stand, output, case):
    stand = stand.resolve(strict=True)
    text = stand.read_text(encoding="utf-8")
    data = tomllib.loads(text)["stand"]
    base = data["base"]
    if data["backend"] != "native" or not base.get("copy_path"):
        raise ValueError("Нужен нативный стенд с зарегистрированной копией")
    if data.get("runtime") != "forms" and Path(data.get("launcher", "")).name != "form_launcher77.py":
        raise ValueError("Нужен профиль forms")
    # The reader of run-status never resolves paths into a database. Bind
    # the same spelling the copy operation will record, even for junctions.
    original = (stand.parent / base["path"]).resolve(strict=True)
    target = (stand.parent / base["copy_path"]).resolve()
    if output.is_relative_to(original) or output.is_relative_to(target):
        raise ValueError("Путь проекта попал внутрь базы или копии")
    for key in ("path", "copy_path"):
        actual = (stand.parent / base[key]).resolve().as_posix()
        text, count = re.subn(rf'(?m)^"?{key}"?\s*=.*$', lambda _: f'{key} = {json.dumps(actual)}', text)
        if count != 1:
            raise ValueError(f"Неоднозначный путь {key}")
    # stand-init normally stores helper and identity relative to stand.toml.
    # Rebase only path declarations, not the identically named tool hashes.
    paths = [(key, value, "stand.paths") for key, value in data["paths"].items()]
    if "launcher" in data:
        paths.append(("launcher", data["launcher"], "stand"))
    for key, value, section in paths:
        if Path(value).is_absolute():
            continue
        actual = (stand.parent / value).resolve(strict=True).as_posix()
        pattern = rf'(?ms)(^\[{re.escape(section)}\]\s*[^\[]*?^"?{re.escape(key)}"?\s*=)[^\n]*'
        text, count = re.subn(pattern, lambda m: m[1] + " " + json.dumps(actual), text)
        if count != 1:
            raise ValueError(f"Неоднозначный путь {section}.{key}")
    tomllib.loads(text)
    source = scenario(case)
    profile = f'''schema_version = 1

[project]
id = "document-form-033"

[build]
template = "form.ert"
source = "module.1s"
encoding = "utf-8"

[configuration]
modules = "configuration"

[deadlines]
open_timeout_s = 240
calculation_timeout_s = 120
cancel_timeout_s = 15
shutdown_timeout_s = 30
total_timeout_s = 600

{source}'''
    tomllib.loads(profile)
    output.mkdir(parents=True, exist_ok=False)
    (output / "configuration").mkdir()
    shutil.copyfile(original / "ExtForms/rp14q1.GRP/FIO.ERT", output / "form.ert")
    shutil.copyfile(ROOT / "research/forms/probe_module77.1s", output / "module.1s")
    (output / "project.toml").write_text(profile, encoding="utf-8", newline="\n")
    (output / "stand.toml").write_text(text, encoding="utf-8", newline="\n")
    suite = 'schema_version = 1\n[suite]\nid = "document-form-033"\n'
    for name in (["first", "repeat"] if case != "same-total" else ["control"]):
        suite += f'\n[[scenarios]]\nid = "{name}"\nproject = "project.toml"\n'
    (output / "suite.toml").write_text(suite, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stand", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", choices=("before", "same-total", "day-boundary"), default="before")
    args = parser.parse_args()
    prepare(args.stand, args.output.resolve(), args.case)
