"""Prepare the task 126 matrix on a qualified headless test stand."""

import argparse
import json
from pathlib import Path

from probe_context77 import COMPILE, one_line
from probe_rules77 import module_text, project_text

CASES = Path(__file__).resolve().parents[2] / "tests/fixtures/lint77/return_comparison.json"


def prepare(root, template):
    root.mkdir(parents=True)
    driver = (Path(__file__).resolve().parents[2] / "examples/full-cycle/module.1s").read_text("utf-8")
    driver = driver[driver.index("Функция Harness77Контроль"):]
    lines = ['    Итог77 = "";']
    cases = json.loads(CASES.read_text("utf-8"))
    for case in cases:
        name, body = case["name"], case["body"]
        prefix = "Функция Сравнить77(А, Б)\n    " + body + "\nКонецФункции\n\n"
        lines.append(f'    Сообщить("harness77-return:{name}");')
        lines.append(f'    Итог77 = Итог77 + "|" + Компилировать77({one_line(prefix.strip())}, Контекст, 0, 0);')
        if name not in {"plain", "fixed", "grouped", "english", "english_grouped", "methods"}:
            continue
        folder = root / name
        folder.mkdir()
        source = prefix + driver.replace("6 * 7", "Сравнить77(1, 1) * 10 + Сравнить77(1, 2)")
        (folder / "module.1s").write_text(source, "utf-8")
        (folder / "project.toml").write_text(f"""schema_version = 1
[project]
id = "return-{name}"
[build]
template = {json.dumps(template.resolve().as_posix(), ensure_ascii=False)}
source = "module.1s"
encoding = "utf-8"
[[platform.tests]]
name = "comparison"
command = "execute"
expect = "passed"
expect_value = "10"
[deadlines]
open_timeout_s = 60
calculation_timeout_s = 120
cancel_timeout_s = 15
shutdown_timeout_s = 30
total_timeout_s = 240
""", "utf-8")
    lines.append("    Возврат Итог77;")
    text = module_text(dict(procedures=COMPILE, control="\n".join(lines)))
    (root / "module.1s").write_text(text, "utf-8")
    expected = "".join("|ok" if case["compiles"] else "|0" for case in cases)
    (root / "project.toml").write_text(project_text(template.resolve(strict=True), 120, expect_value=expected), "utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--template", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.output, args.template)
