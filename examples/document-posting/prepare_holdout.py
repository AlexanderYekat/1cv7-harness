"""Prepare two posting tests and one shared faulty module on a qualified test stand."""

import argparse
import json
from pathlib import Path
import tomllib

from harness77.config77 import load_stand
from harness77.md77 import read_module


HERE = Path(__file__).resolve().parent
MODULE = "Документ.ГотоваяПродукция.МодульДокумента"


def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Ожидалось одно вхождение {old!r}. Проверьте версию примера и базы.")
    return source.replace(old, new)


def prepare(stand_path, destination):
    stand = load_stand(stand_path)
    base = stand.base
    template = (base / "ExtForms/rp14q1.GRP/FIO.ERT").resolve(strict=True)
    source = (HERE.parents[1] / "research/forms/probe_module77.1s").resolve(strict=True)
    original = read_module(base / "1Cv7.MD", MODULE)
    broken = replace_once(original, "Операция.Сумма = Сумма;", "Операция.Сумма = Стоимость;")
    visible = (HERE / "scenario.toml").read_text(encoding="utf-8")
    holdout = replace_once(visible, "Док77.Количество = 2;", "Док77.Количество = 5;")
    holdout = replace_once(holdout, "Док77.Стоимость = 20;", "Док77.Стоимость = 7;")
    holdout = replace_once(holdout, "Док77.Сумма = 40;", "Док77.Сумма = 35;")
    holdout = replace_once(holdout, "43>40:2:40;", "43>40:5:35;")

    destination.mkdir(parents=True, exist_ok=False)
    module = destination / "md" / Path(*MODULE.split(".")).with_suffix(".1s")
    module.parent.mkdir(parents=True)
    module.write_text(broken, encoding="utf-8", newline="\n")
    profiles = ((1, "visible.toml", visible), (2, "holdout.toml", holdout))
    suite = ['schema_version = 1', '[suite]', 'id = "posting"', '']
    for index, name, scenario in profiles:
        header = [
            'schema_version = 1', '[project]', f'id = "posting-{index}"', '[build]',
            f'template = {json.dumps(template.as_posix(), ensure_ascii=False)}',
            f'source = {json.dumps(source.as_posix(), ensure_ascii=False)}',
            'encoding = "utf-8"', '[configuration]', 'modules = "md"', '[deadlines]',
            'open_timeout_s = 240', 'calculation_timeout_s = 120', 'cancel_timeout_s = 15',
            'shutdown_timeout_s = 30', 'total_timeout_s = 600', '', '',
        ]
        profile = "\n".join(header) + scenario
        tomllib.loads(profile)
        (destination / name).write_text(profile, encoding="utf-8", newline="\n")
        suite += ['[[scenarios]]', f'id = "document-{index}"', f'project = "{name}"', '']
    (destination / "suite.toml").write_text("\n".join(suite), encoding="utf-8", newline="\n")
    return module


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stand", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="new directory")
    args = parser.parse_args()
    print(prepare(args.stand, args.output))
