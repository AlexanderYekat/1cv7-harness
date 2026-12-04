"""Build two interactive 1C 7.7 ERT examples from a supplied template."""

import argparse
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys


HERE = Path(__file__).resolve().parent


def control(kind, x, y, width, height, **properties):
    return {"class": kind, "x": x, "y": y, "width": width, "height": height, **properties}


def layout(dialog, example):
    frame = dialog["form"]
    width = max(frame["width"], 300)
    content_width = width - 16
    if example == "order-tree":
        caption = "Заказ, товары и партии"
        controls = [
            control("TABLE", 8, 18, content_width, 94, identifier="Заказ77"),
            control("BUTTON", 8, 118, 60, 14, caption="Раскрыть", formula="РаскрытьВетвь()"),
            control("BUTTON", 72, 118, 60, 14, caption="Свернуть", formula="СвернутьВетвь()"),
            control("BUTTON", 136, 118, 70, 14, caption="Проверить", formula="ПроверитьЗаказ()"),
        ]
        reserved_height = 140
    else:
        caption = "Подбор товаров по остаткам"
        controls = [
            control("STATIC", 8, 16, content_width, 12, caption="Товары на складах"),
            control("BUTTON", 8, 30, content_width, 62, caption="Товары",
                    formula="ДействиеШаблона()", identifier="Товары77"),
            control("STATIC", 8, 96, content_width, 12, caption="Подбор. Перетащите товар из верхней таблицы."),
            control("BUTTON", 8, 110, content_width, 62, caption="Подбор",
                    formula="ДействиеШаблона()", identifier="Корзина77"),
            control("BUTTON", 8, 177, 87, 14, caption="Показать остатки", formula="ПоказатьОстатки()"),
            control("BUTTON", 99, 177, 104, 14, caption="Добавить выбранный", formula="ДобавитьВыбранный()"),
            control("BUTTON", 208, 177, 70, 14, caption="Проверить", formula="ПроверитьПодбор()"),
        ]
        reserved_height = 200

    # Preserve the original records and give unnamed controls a name that
    # the form module can use to hide them.
    for item in dialog["controls"]:
        item["y"] += reserved_height
        if not item.get("identifier"):
            item["identifier"] = f"Шаблон77Элемент{item['id']}"
        if item.get("formula"):
            item["formula"] = "ДействиеШаблона()"
    frame.update(caption=caption, width=width, height=frame["height"] + reserved_height)
    dialog["controls"].extend(controls)
    return dialog


def status_bitmap():
    width, height = 32, 16
    green_points = {(3, 7), (4, 8), (5, 9), (6, 10), (7, 9), (8, 8), (9, 7), (10, 6), (11, 5)}
    red_points = {(x, x) for x in range(4, 12)} | {(x, 15 - x) for x in range(4, 12)}
    pixels = bytearray()
    for y in range(height - 1, -1, -1):
        for column in range(width):
            icon, x = divmod(column, 16)
            points = green_points if icon == 0 else red_points
            if (x, y) in points or (x, y - 1) in points:
                pixels.extend((70, 140, 25) if icon == 0 else (25, 32, 190))
            else:
                pixels.extend((128, 128, 0))
    return (struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
            + struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 0, 0, 0, 0)
            + pixels)


def run_harness(out, log, *arguments):
    result = subprocess.run([sys.executable, "-B", "-m", "harness77", *map(str, arguments)], capture_output=True)
    log_file = out / (log + ".log")
    log_file.write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise ValueError(f"{log}: exit {result.returncode}, see {log_file}")


def hide_template_controls(source, controls):
    statements = "".join(f"    Форма.{item['identifier']}.Видимость(0);\n" for item in controls)
    return source.replace("    // @TEMPLATE_VISIBILITY@\n", statements)


def native_project(name):
    if name == "order-tree":
        operations = ('{ click = "Раскрыть" }, { click = "Свернуть" }, { click = "Проверить" }, '
                      '{ message = "Заказ 77: 6 / 970; Кабель: 5 / 660; К-100: 3 / 360" }')
    else:
        operations = ('{ click = "Показать остатки" }, { click = "Добавить выбранный" }, '
                      '{ click = "Добавить выбранный" }, { click = "Проверить" }, '
                      '{ message = "Кабель + датчик: 2 позиции / 8 единиц" }')
    return f'''schema_version = 1
[project]
id = "{name}"
[build]
template = "template.ert"
source = "{name}.1s"
form = "{name}.form.json"
encoding = "utf-8"
[configuration]
modules = "configuration"
[platform.parameters]
steps = [{operations}]
[[platform.tests]]
name = "form-open"
command = "open"
expect = "passed"
expect_value = "1"
[[platform.tests]]
name = "control-state"
command = "result"
expect = "passed"
[deadlines]
open_timeout_s = 420
calculation_timeout_s = 120
cancel_timeout_s = 15
shutdown_timeout_s = 30
total_timeout_s = 840
'''


def prepare(template, out, formex, icpp):
    template = template.resolve(strict=True)
    out = out.resolve()
    out.mkdir()
    shutil.copy2(template, out / "template.ert")
    (out / "configuration").mkdir()
    template_dialog = out / "template.json"
    run_harness(out, "template", "form-extract", template, "--output", template_dialog)
    bitmap = out / "stock-status.bmp"
    bitmap.write_bytes(status_bitmap())
    components = {"order-tree": ("FormEx.dll", formex), "product-picker": ("1cpp.dll", icpp)}
    for name, (dll_name, component) in components.items():
        description = json.loads(template_dialog.read_bytes())
        original_controls = description["controls"].copy()
        layout(description, name)
        description_file = out / (name + ".form.json")
        description_file.write_text(json.dumps(description, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        source = (HERE / (name + ".1s")).read_text(encoding="utf-8")
        source = hide_template_controls(source, original_controls)
        if component is not None:
            source = source.replace(dll_name, str(component.resolve(strict=True)).replace('"', '""'))
        source_file = out / (name + ".1s")
        source_file.write_text(source.replace("@STATUS_BITMAP@", str(bitmap).replace('"', '""')),
                               encoding="utf-8")
        processing = out / (name + ".ert")
        run_harness(out, name, "build", "--template", template, "--source", source_file, "--encoding", "utf-8",
                    "--form", description_file, "--output", processing)
        checked = out / (name + ".verified-form.json")
        run_harness(out, name + "-form", "form-extract", processing, "--output", checked)
        (out / (name + ".project.toml")).write_text(native_project(name), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--formex", type=Path, help="explicit qualified path to the 32-bit FormEx DLL")
    parser.add_argument("--icpp", type=Path, help="explicit qualified path to the 32-bit 1cpp DLL")
    args = parser.parse_args()
    try:
        prepare(args.template, args.output, args.formex, args.icpp)
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
