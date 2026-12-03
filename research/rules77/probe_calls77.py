"""Prepare a headless 7.70.027 project that compiles call/return probes without executing them."""
import argparse
import json
from pathlib import Path

from probe_context77 import COMPILE, one_line
from probe_rules77 import module_text, project_text
from harness77.catalog77 import load_packaged
from harness77.lint77 import load_catalog


CASES = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'lint77' / 'calls.json'

# Each argument is an assignable variable. Разм/Dim requires an array name.
COUNTS = '''Функция ПроверитьВызовы77(Имя77, НуженМассив77)
    Итог77 = ""; Аргументы77 = "";
    Начало77 = "Процедура Проба77(П77)" + РазделительСтрок + "Перем М77[2];" + РазделительСтрок;
    Для Н77 = 0 По 8 Цикл
        Вызов77 = Имя77 + "(" + Аргументы77 + ");" + РазделительСтрок + "КонецПроцедуры";
        Итог77 = Итог77 + "|" + Компилировать77(Начало77 + Вызов77, Контекст, 0, 0);
        Итог77 = Итог77 + "|" + Компилировать77(Начало77 + "Р77 = " + Вызов77, Контекст, 0, 0);
        Если Н77 > 0 Тогда Аргументы77 = Аргументы77 + ","; КонецЕсли;
        Если (Н77 = 0) И (НуженМассив77 = 1) Тогда
            Аргументы77 = Аргументы77 + "М77";
        ИначеЕсли (Н77 = 0) И (Имя77 = "?") Тогда
            Аргументы77 = Аргументы77 + "П77 = 1";
        Иначе
            Аргументы77 = Аргументы77 + "П77";
        КонецЕсли;
    КонецЦикла;
    Возврат Итог77;
КонецФункции
'''


def prepare(template: Path, output: Path):
    catalog = load_catalog()
    lines, expected = ['    Итог77 = "";'], []

    def probe(source, compiles):
        lines.append(f'    Итог77 = Итог77 + "|" + Компилировать77({one_line(source)}, Контекст, 0, 0);')
        expected.append(compiles)

    for name, signature in sorted(catalog.builtin_signatures.items()):
        lines.append(f'    Сообщить("harness77-call:{name}");')
        array = int(name in {'разм', 'dim'})
        lines.append(f'    Итог77 = Итог77 + ПроверитьВызовы77("{name}", {array});')
        for count in range(9):
            accepted = signature.accepts(count)
            expected.extend((accepted, accepted and not signature.procedure))

    names = {i['name_ru'] or i['title_ru'] for i in load_packaged()['items'] if i['kind'] == 'global_function'}
    for name in sorted(names):
        for count in range(2, 7):
            if catalog.builtin_signatures[name.casefold()].accepts(count):
                for slot in range(count):
                    args = ['П77'] * count
                    if name == '?':
                        args[0] = 'П77 = 1'
                    args[slot] = ''
                    probe(f'Процедура Проба77(П77)\n{name}({",".join(args)});\nКонецПроцедуры',
                          name != '?' and name.casefold() not in catalog.reserved)
    for index, case in enumerate(json.loads(CASES.read_text(encoding='utf-8')), 1):
        lines.append(f'    Сообщить("harness77-module:{index}");')
        probe(case['source'], 'error' not in case)

    lines.append('    Возврат Итог77;')
    module = module_text(dict(procedures=COMPILE + COUNTS, control='\n'.join(lines)))
    verdicts = ''.join('|ok' if compiles else '|0' for compiles in expected)
    project = project_text(template.resolve(strict=True), 300, expect_value=verdicts)
    output.mkdir(parents=True, exist_ok=False)
    (output / 'module.1s').write_text(module, encoding='utf-8')
    (output / 'project.toml').write_text(project, encoding='utf-8')
    return len(expected)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(f'Проверок компиляции: {prepare(args.template, args.output)}')
