"""Prepare a file-only demo or bind a reviewed draft to a specific template."""
import argparse
import json
from pathlib import Path
import shutil
import sys

from harness77 import form77, md77
from harness77.report77 import sha256_file

HERE = Path(__file__).resolve().parent
CARD = "Справочник/Номенклатура/ФормаЭлемента"
CHECK = "Документ/ЧекККМ/Форма.1s"
DRAFT = ("modules.json", "ГлобальныйМодуль.1s", CARD + ".1s", CARD + ".json", CHECK)


def demo(template, folder, schema):
    # Test scaffolding lives outside the installed package. Only the file demo
    # needs a checkout. Never open this miniature container in 1C.
    sys.path.insert(0, str(HERE.parents[1] / "tests"))
    from test_schema77 import fixture, HANDLERS

    template.write_bytes(fixture())
    md77.extract(template, folder)
    card = folder / (CARD + ".json")
    desc = json.loads(card.read_text("utf-8"))
    desc["controls"].extend([
        {"class": "COMBOBOX", "identifier": "Группы", "formula": "ВыбранаГруппа()",
         "layer": "Основной", "x": 12, "y": 16, "width": 120, "height": 70},
        {"class": "BUTTON", "caption": "Очистить", "formula": "СброситьГруппу()",
         "layer": "Основной", "x": 137, "y": 16, "width": 65, "height": 14},
    ])
    card.write_text(form77.dumps(desc), "utf-8")
    choices = "\n".join(f'    Группы.ДобавитьЗначение(Перечисление.ГруппыМаркировки.{v["name"]}, "{v["caption"]}");'
                        for v in schema["enumeration"]["values"])
    (folder / (CARD + ".1s")).write_text(f'''Процедура ВыгрузкаЭ02()
КонецПроцедуры

Процедура ПриОткрытии()
    Группы.УдалитьВсе();
    Группы.ДобавитьЗначение(ПолучитьПустоеЗначение("Перечисление.ГруппыМаркировки"), "Не маркируется");
{choices}
    Группы.ТекущаяСтрока(Макс(1, Группы.НайтиЗначение(ГруппаМаркировки)));
КонецПроцедуры

Процедура ВыбранаГруппа()
    Если (Форма.ТолькоПросмотр() = 0) И (Группы.ТекущаяСтрока() > 0) Тогда
        ГруппаМаркировки = Группы.ПолучитьЗначение(Группы.ТекущаяСтрока());
    КонецЕсли;
КонецПроцедуры

Процедура СброситьГруппу()
    Если Форма.ТолькоПросмотр() = 0 Тогда
        Группы.ТекущаяСтрока(1);
        ВыбранаГруппа();
    КонецЕсли;
КонецПроцедуры
''', "utf-8")
    (folder / CHECK).write_text(HANDLERS, "utf-8")


def prepare(args):
    schema = json.loads((HERE / "schema77.json").read_text("utf-8"))
    if args.demo:
        args.output.mkdir(parents=True)
        template, folder = args.output / "demo.MD", args.output / "modules"
        demo(template, folder, schema)
    else:
        template, folder = args.template, args.output
        index = json.loads((args.draft / "modules.json").read_text("utf-8-sig"))
        if index["md"]["sha256"] != sha256_file(template):
            raise ValueError("Индекс черновика относится к другому MD")
        folder.mkdir(parents=True)
        for name in DRAFT:
            path = folder / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(args.draft / name, path)
    schema["template_sha256"] = sha256_file(template)
    (folder / "schema77.json").write_text(json.dumps(schema, indent=2, ensure_ascii=False) + "\n", "utf-8")
    return md77.build(template, folder, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--template", type=Path)
    parser.add_argument("--draft", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.demo and (args.template or args.draft)) or (not args.demo and not (args.template and args.draft)):
        parser.error("выберите --demo либо --template MD --draft DIR")
    print(json.dumps(prepare(args), ensure_ascii=False, indent=2))
