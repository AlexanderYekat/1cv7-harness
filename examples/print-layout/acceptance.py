"""Exercise the installed CLI and a real 7.7 headless stand using a new output directory."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tomllib


HERE = Path(__file__).resolve().parent


def cli(*args):
    completed = subprocess.run([sys.executable, "-m", "harness77", *map(str, args)],
                               check=True, stdout=subprocess.PIPE, encoding="utf-8")
    return json.loads(completed.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, required=True, help="Рабочий шаблон ERT для данного стенда")
    parser.add_argument("--stand", type=Path, required=True, help="Профиль нативного headless-стенда")
    parser.add_argument("--output", type=Path, required=True, help="Новый каталог результатов")
    args = parser.parse_args()
    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    initial, updated = root / "initial.ert", root / "updated.ert"
    cli("print-form", "create", "--container", args.template, "--new-sheet", "МакетКонтроля",
        "--spec", HERE / "layout.json", "--output", initial)
    sheets = cli("print-form", "sheets", initial)
    stream = next(s["path"] for s in sheets if s["title"] == "МакетКонтроля")
    before = cli("print-form", "read", initial, "--sheet", stream)
    cli("print-form", "edit", initial, "--sheet", stream, "--spec", HERE / "changes.json", "--output", updated)
    after = cli("print-form", "read", updated, "--sheet", stream)
    for name, description in [("before", before), ("after", after)]:
        (root / f"{name}.json").write_text(json.dumps(description, ensure_ascii=False, indent=2), encoding="utf-8")
    if before["cells"]["R1C1"]["text"] != "Акт" or after["cells"]["R1C1"]["text"] != "Акт передачи":
        raise ValueError("Изменение макета не подтверждено")
    code = (HERE / "module.1s").read_text(encoding="utf-8")
    setup = cli("print-form", "page-setup", "--spec", HERE / "page.json")["source"]
    (root / "module.1s").write_text(code.replace("// PAGE_SETUP", setup).replace("@OUTPUT@", str(root)),
                                    encoding="utf-8")
    project = (HERE / "project.toml").read_text(encoding="utf-8")
    stand = tomllib.loads(args.stand.read_text(encoding="utf-8-sig"))["stand"]
    if stand.get("runtime") == "headless":
        (root / "configuration").mkdir()
        project += '\n[configuration]\nmodules = "configuration"\n'
    (root / "project.toml").write_text(project, encoding="utf-8")
    report = cli("run", "--project", root / "project.toml", "--stand", args.stand, "--output-root", root / "runs")
    if not report["platform_checked"] or report["status"] != "passed":
        raise ValueError("Нужен успешный запуск 1С на нативном стенде")
    check = cli("print-form", "check", root / "result.mxl", "--expect", HERE / "expected.json")
    # 7.7's own HTML exporter provides an independent observation of the appearance.
    html = (root / "result.htm").read_text(encoding="cp1251")
    for fragment in ('<FONT SIZE=6><B>Акт передачи</B></FONT>', '<I>Отдел 42</I>'):
        if fragment not in html:
            raise ValueError(f"Оформление в экспорте 1С отличается: {fragment}")
    print(json.dumps({"run_id": report["run_id"], **check}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
