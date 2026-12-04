"""Compare module syntax and flow observations with 7.70.027 on a headless stand."""
import argparse
import json
from pathlib import Path

from probe_context77 import COMPILE, one_line
from probe_rules77 import module_text, project_text


CASES = Path(__file__).resolve().parents[2] / 'tests/fixtures/lint77/flow-syntax.json'

QUERIES = [
    ('Б = Справочник.Банки.ТекущийЭлемент; Группировка Б;', '1'),
    ('Б = ; Группировка Б;', 'E'),
]


def prepare(template, output, qualify):
    lines = ['    Итог77 = "";']
    expected = []
    for body, error_column in json.loads(CASES.read_text(encoding='utf-8')):
        source = f'Процедура Проба77(А)\n{body}\nКонецПроцедуры'
        lines.append(f'    Итог77 = Итог77 + "|" + Компилировать77({one_line(source)}, Контекст, 0, 0);')
        expected.append('ok' if error_column is None else '0')
    lines.extend([
        '    Если 0 = 1 Тогда Условная77 = 7; КонецЕсли;',
        '    Итог77 = Итог77 + "|" + СокрЛП(ТипЗначения(Условная77));',
        '    Спр77 = СоздатьОбъект("Справочник.Банки"); Спр77.Новый(); Копия77 = Спр77;',
        '    Копия77.КоррСчет = "42"; Итог77 = Итог77 + "|" + СокрЛП(Спр77.КоррСчет);',
        '    Попытка Ответ77 = Копия77.Нет77; Итог77 = Итог77 + "|ok";',
        '    Исключение Итог77 = Итог77 + "|field-error"; КонецПопытки;',
        '    Запрос77 = СоздатьОбъект("Запрос");',
    ])
    expected.extend(['0', '42', 'field-error'])
    for query, value in QUERIES:
        lines.extend([f'    Попытка Ответ77 = Запрос77.Выполнить({one_line(query)});',
                      '    Итог77 = Итог77 + "|" + СокрЛП(Ответ77);',
                      '    Исключение Итог77 = Итог77 + "|E"; КонецПопытки;'])
        expected.append(value)
    lines.append('    Возврат Итог77;')
    output.mkdir(parents=True, exist_ok=False)
    (output / 'configuration').mkdir()
    module = module_text(dict(procedures=COMPILE, control='\n'.join(lines)))
    (output / 'module.1s').write_text(module, encoding='utf-8')
    expectation = '|' + '|'.join(expected) if qualify else None
    project = project_text(template.resolve(strict=True), 120, expect_value=expectation)
    (output / 'project.toml').write_text(project + '\n[configuration]\nmodules = "configuration"\n',
                                         encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--qualify', action='store_true')
    args = parser.parse_args()
    prepare(args.template, args.output, args.qualify)
