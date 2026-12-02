"""Prepare a native harness77 project checking both sides of an external form call."""
import argparse
import json
from pathlib import Path

from harness77.ert_module import replace_text
from probe_rules77 import module_text


REPLY = 'СписокЗначений/ping'
CASES = [
    ('visible', 0, '1/ГрупповойКонтекст/Поле агрегатного объекта не обнаружено (Получить)/' + REPLY),
    ('refuse', 0, '0/СписокЗначений/' + REPLY),
    ('close', 0, '1/ГрупповойКонтекст/pending/' + REPLY),
    ('refuse', 1, '0/СписокЗначений/' + REPLY),
    ('close', 1, '0/Строка/yes/closed/' + REPLY),
]


def prepare(template, output):
    output.mkdir(parents=True, exist_ok=False)
    (output / 'configuration').mkdir()
    inputs = Path(__file__).with_name('form_parameter')
    child = output / 'child.ert'
    replace_text(template, inputs / 'child.1s', child)
    procedures = (inputs / 'caller.1s').read_text(encoding='utf-8')
    expressions = [f'ПроверитьОткрытие("{mode}", {modal}, Путь)' for mode, modal, _ in CASES]
    control = f'    Путь = "{child}";\n    Возврат ' + ' + "|"\n        + '.join(expressions) + ';'
    (output / 'module.1s').write_text(module_text(dict(procedures=procedures, control=control)), encoding='utf-8')
    expected = '|'.join(value for _, _, value in CASES)
    project = f'''schema_version = 1
[project]
id = "form-parameter"
[build]
template = {json.dumps(template.as_posix(), ensure_ascii=False)}
source = "module.1s"
encoding = "utf-8"
[configuration]
modules = "configuration"
[[platform.tests]]
name = "form-parameter-round-trips"
command = "execute"
expect = "passed"
expect_value = "{expected}"
[deadlines]
open_timeout_s = 180
calculation_timeout_s = 65
cancel_timeout_s = 15
shutdown_timeout_s = 30
total_timeout_s = 310
'''
    (output / 'project.toml').write_text(project, encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--template', required=True, type=Path, help='native FIO.ERT template')
    parser.add_argument('--output', required=True, type=Path, help='new project directory')
    args = parser.parse_args()
    prepare(args.template.resolve(), args.output.resolve())
