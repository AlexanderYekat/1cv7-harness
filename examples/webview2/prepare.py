"""Prepare the 1C 7.7 form that sends a string to a local WebView2 page and reads its reply."""

import argparse
from pathlib import Path

from harness77.artifacts import _container
from harness77.ert_module import decode_dialog
from harness77.form77 import describe, dialog_entry, dumps, rebuild


HERE = Path(__file__).resolve().parent


def prepare(template, output):
    template_bytes = template.read_bytes()
    compound, _, _ = _container(template_bytes)
    dialog = decode_dialog(compound.read_stream(dialog_entry(compound)))
    form = describe(dialog)
    form["form"].update(caption="Обмен с WebView2", width=295, height=181)
    controls = form["controls"]
    classes = [control["class"] for control in controls]
    if classes == ["BUTTON"]:
        controls.extend([
            {"class": "BUTTON", "height": 14},
            {"class": "BMASKED", "identifier": "выбДатаНач", "height": 14, "type": {"kind": "date"}},
        ])
    elif classes != ["BUTTON", "BUTTON", "BMASKED"]:
        raise ValueError("supply a report with one button, e.g. rp14q1.GRP/REKLAMA.ERT")
    first, second, date = controls
    first.update(caption="Открыть", formula="ОткрытьПоле77()", x=7, y=157, width=84)
    second.update(caption="Отправить", formula="Отправить77()", x=99, y=157, width=84)
    date.update(x=98, y=134, width=84)
    controls.extend([
        {"class": "STATIC", "identifier": "ВебПоле77", "caption": "WebView2",
         "x": 7, "y": 17, "width": 280, "height": 110},
        {"class": "STATIC", "caption": "Дата документа", "x": 7, "y": 135, "width": 80, "height": 12},
        {"class": "BUTTON", "caption": "Прочитать", "formula": "Прочитать77()",
         "x": 191, "y": 157, "width": 84, "height": 14},
    ])
    profile = str(output.resolve() / "browser-profile").replace('"', '""')
    source = (HERE / "module.1s").read_text(encoding="utf-8")
    source = source.replace("@BROWSER_PROFILE@", profile)
    rebuild(dialog, form, source)
    output.mkdir(parents=True, exist_ok=False)
    (output / "configuration").mkdir()
    (output / "template.ert").write_bytes(template_bytes)
    (output / "module.1s").write_text(source, encoding="utf-8")
    (output / "form.json").write_text(dumps(form), encoding="utf-8")
    (output / "project.toml").write_bytes((HERE / "project.toml").read_bytes())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--template", type=Path,
                        default=HERE.parents[1] / ".local/bases/base-for-test/ExtForms/rp14q1.GRP/REKLAMA.ERT",
                        help="native external report with one button")
    args = parser.parse_args()
    if not args.template.is_file():
        parser.error("supply the path to a native report with --template")
    prepare(args.template, args.output)
