"""Prepare a headless project comparing condition headers with the native 7.7 compiler."""
import argparse
import json
from pathlib import Path

from probe_context77 import COMPILE, one_line
from probe_rules77 import module_text, project_text


CASES = Path(__file__).resolve().parents[2] / 'tests' / 'fixtures' / 'lint77' / 'conditions.json'


def prepare(template, output):
    cases = json.loads(CASES.read_text(encoding='utf-8'))
    lines = ['    Итог77 = "";']
    for index, header in enumerate(cases, start=1):
        end = 'КонецЦикла;' if header.startswith('Пока ') else 'КонецЕсли;'
        source = f'Процедура Проба77(Ф77, А77, Б77)\n{header}\n{end}\nКонецПроцедуры'
        lines.append(f'    Сообщить("harness77-condition:{index}");')
        lines.append(f'    Итог77 = Итог77 + "|" + Компилировать77({one_line(source)}, Контекст, 0, 0);')
    lines.append('    Возврат Итог77;')
    module = module_text(dict(procedures=COMPILE, control='\n'.join(lines)))
    expected = ''.join('|ok' if compiles else '|0' for compiles in cases.values())
    project = project_text(template.resolve(strict=True), 120, expect_value=expected)
    output.mkdir(parents=True, exist_ok=False)
    (output / 'module.1s').write_text(module, encoding='utf-8')
    (output / 'project.toml').write_text(project, encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    prepare(args.template, args.output)
