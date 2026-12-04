"""Compile both members of every published lint77 rule pair on a copied base."""
import argparse
import json
from pathlib import Path

from probe_context77 import COMPILE, one_line
from probe_rules77 import module_text, project_text


PAIRS = Path(__file__).resolve().parents[2] / 'tests/fixtures/lint77/rule-pairs.json'


def prepare(template, output):
    lines, expected = ['    Итог77 = "";'], []
    for pair in json.loads(PAIRS.read_text(encoding='utf8')):
        for side in ('bad', 'good'):
            body = pair[side]
            source = ('Процедура Помощник77(А77)\nКонецПроцедуры\n'
                      f'Процедура Проба77(А77, П77)\n{body}\nКонецПроцедуры')
            lines.append(f'    Сообщить("harness77-rule:{pair["rule"]}:{side}");')
            lines.append(f'    Итог77 = Итог77 + "|" + Компилировать77({one_line(source)}, Контекст, 1, 0);')
            expected.append('ok' if side == 'good' or pair['compiles'] else '0')
    for expression in ('?(1 = 1, 7, Деление77(0))', '?(0 = 1, Деление77(0), 7)'):
        lines.extend([f'    Попытка Итог77 = Итог77 + "|" + СокрЛП({expression});',
                      '    Исключение Итог77 = Итог77 + "|E"; КонецПопытки;'])
        expected.append('7')
    lines.append('    Возврат Итог77;')
    output.mkdir(parents=True, exist_ok=False)
    (output/'configuration').mkdir()
    procedures = COMPILE + '\nФункция Деление77(Д77)\nВозврат 1 / Д77;\nКонецФункции\n'
    (output/'module.1s').write_text(module_text(dict(procedures=procedures, control='\n'.join(lines))), encoding='utf8')
    project = project_text(template.resolve(strict=True), 120, expect_value='|'+'|'.join(expected))
    (output/'project.toml').write_text(project+'\n[configuration]\nmodules = "configuration"\n', encoding='utf8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    prepare(args.template, args.output)
