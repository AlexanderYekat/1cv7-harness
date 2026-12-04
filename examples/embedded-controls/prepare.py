"""Prepare an embedded Shell.Explorer.2 sample over the full-cycle ERT template."""

import argparse
from pathlib import Path

from harness77.artifacts import _container
from harness77.ert_module import decode_dialog
from harness77.form77 import describe, dialog_entry, dumps, rebuild


HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent / "full-cycle" / "form.ert"
EXPECTED = "calendar:8;clicked:1;month:2026-03;description:bold"


def prepare(template, destination):
    original = template.read_bytes()
    compound, _, _ = _container(original)
    dialog = decode_dialog(compound.read_stream(dialog_entry(compound)))
    description = describe(dialog)
    controls = description["controls"]
    if len(controls) != 3 or [item["class"] for item in controls] != ["BUTTON", "BUTTON", "BMASKED"]:
        raise ValueError("expected the three controls of examples/full-cycle/form.ert")
    description["form"].update(caption="Загрузка, продажи и описание", width=440, height=325)
    for index, control in enumerate(controls):
        control.update(x=12 + 70 * index, y=302)
    controls.extend([
        {"class": "STATIC", "caption": "HTML", "identifier": "Панель77",
         "x": 12, "y": 20, "width": 410, "height": 246,
         "activex": {"progid": "Shell.Explorer.2", "factory": "СоздатьПанель77"}},
        {"class": "BUTTON", "caption": "Прочитать описание", "formula": "ПрочитатьОписание77()",
         "x": 12, "y": 277, "width": 118, "height": 17},
    ])
    document = (HERE / "panel.html").read_text(encoding="utf-8").splitlines()
    escaped = (line.replace('"', '""') for line in document)
    literals = " +\n".join(f'        "{line}"' for line in escaped)
    source = (HERE / "module.1s").read_text(encoding="utf-8")
    procedure = "Функция РазметкаПанели77()\n    Возврат\n" + literals + ";\nКонецФункции\n\n"
    # Keep the leading Перем declarations ahead of the generated function.
    split = source.index("\n") + 1
    source = source[:split] + "\n" + procedure + source[split:]
    source.encode("cp1251")
    rebuild(dialog, description, source)

    profile = f'''schema_version = 1
[project]
id = "embedded-html"
[build]
template = "template.ert"
source = "module.1s"
form = "form.json"
encoding = "utf-8"
[configuration]
modules = "configuration"
[platform]
parameters = {{ click_id = 4156 }}
[[platform.tests]]
name = "form-open"
command = "open"
expect = "passed"
expect_value = "1"
[[platform.tests]]
name = "browser-dom-roundtrip"
command = "result"
expect = "passed"
expect_value = "{EXPECTED}"
[deadlines]
open_timeout_s = 240
calculation_timeout_s = 120
cancel_timeout_s = 15
shutdown_timeout_s = 30
total_timeout_s = 600
'''
    destination.mkdir(parents=True)
    (destination / "configuration").mkdir()
    (destination / "template.ert").write_bytes(original)
    (destination / "module.1s").write_text(source, encoding="utf-8", newline="\n")
    (destination / "form.json").write_text(dumps(description), encoding="utf-8")
    (destination / "project.toml").write_text(profile, encoding="utf-8")
    return destination / "project.toml"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=TEMPLATE)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(prepare(args.template, args.output).resolve())


if __name__ == "__main__":
    main()
