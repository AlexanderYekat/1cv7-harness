"""Build independent input-dialog cases on the qualified FIO.ERT template."""
import argparse
import json
from pathlib import Path

from harness77 import ert_module, form77

PROMPT = "Сканируйте марку. Пропуск — Отмена или Esc"


def steps(escape, filled):
    cancel = {"key": "Escape"} if escape else {"button": "Отмена"}
    if filled:
        cancel["text"] = "DISCARD-77"
    return [
        {"click": "Подбор"}, {"dialog": PROMPT, **cancel},
        {"message": "Ответ=0, строк=1, марка=[], проверок=0, запросов=1"},
        {"click": "Вручную"}, {"dialog": PROMPT, "button": "OK", "text": "TEST-77"},
        {"message": "Ответ=1, строк=1, марка=[TEST-77], проверок=1, запросов=2"},
        {"click": "Вручную"}, {"dialog": PROMPT, **cancel},
        {"message": "Ответ=0, строк=1, марка=[TEST-77], проверок=1, запросов=3"},
        {"click": "Вручную"}, {"dialog": PROMPT, "button": "OK", "text": "RETRY-77"},
        {"message": "Ответ=1, строк=1, марка=[RETRY-77], проверок=2, запросов=4"},
    ]


def prepare(template, output):
    description = form77.describe(ert_module.extract_dialog(template))
    for control in description["controls"]:
        if control["formula"] == "Очистить()":
            control["caption"] = "Подбор"
        if control["formula"] == "Выполнить()#Закрыть":
            control.update(caption="Вручную", formula="Выполнить()")
    output.mkdir(parents=True, exist_ok=False)
    (output / "configuration").mkdir()
    (output / "form.json").write_text(form77.dumps(description), encoding="utf-8")
    (output / "module.1s").write_bytes(Path(__file__).with_name("module.1s").read_bytes())
    cases = {method + "-" + state: steps(method == "escape", state == "filled")
             for method in ("button", "escape") for state in ("empty", "filled")}
    cases["wrong-title"] = steps(True, True)
    cases["wrong-title"][1]["dialog"] = "Другое окно"
    for name, case in cases.items():
        (output / (name + ".json")).write_text(json.dumps(case, ensure_ascii=False, indent=2), encoding="utf-8")
        profile = f'''schema_version = 4
[project]
id = "dialog-{name}"
[build]
template = {json.dumps(template.resolve().as_posix(), ensure_ascii=False)}
source = "module.1s"
encoding = "utf-8"
form = "form.json"
[configuration]
modules = "configuration"
[platform.parameters]
steps_file = "{name}.json"
[[platform.tests]]
name = "form-open"
command = "open"
expect = "passed"
expect_value = "1"
[[platform.tests]]
name = "scenario"
command = "result"
expect = "passed"
[deadlines]
open_timeout_s = 180
calculation_timeout_s = 120
cancel_timeout_s = 15
shutdown_timeout_s = 45
total_timeout_s = 600
'''
        (output / (name + ".toml")).write_text(profile, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.template, args.output)
