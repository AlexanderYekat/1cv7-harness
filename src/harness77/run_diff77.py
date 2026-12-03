"""Compare the independently read application results of two completed runs."""

import argparse
import json
from pathlib import Path
import sys

from . import structured77
from .report77 import BLOCKED, FAILED, PASSED, exit_code, sha256_bytes


def _read_run(path):
    with path.open(encoding="utf-8") as stream:
        report = json.load(stream)
    if (not isinstance(report, dict) or report.get("schema_version") != 1
            or report.get("tool") != "harness77" or report.get("operation") != "run"
            or report.get("mode") != "full" or report.get("status") not in (PASSED, FAILED)
            or not report.get("finished_at") or not isinstance(report.get("run_id"), str)
            or not report["run_id"]):
        raise ValueError(f"{path}: ожидается отчёт завершённого run")
    inputs, stages = report.get("inputs"), report.get("stages")
    if not isinstance(inputs, dict) or not isinstance(inputs.get("project_id"), str) or not inputs["project_id"]:
        raise ValueError(f"{path}: в отчёте отсутствует идентификатор проекта")
    tests = [stage for stage in stages if isinstance(stage, dict) and stage.get("stage") == "tests"] \
        if isinstance(stages, list) else []
    if len(tests) != 1 or tests[0].get("status") not in (PASSED, FAILED) or not isinstance(tests[0].get("tests"), list):
        raise ValueError(f"{path}: в отчёте отсутствует завершённый этап tests")
    return report, [(index, row) for index, row in enumerate(tests[0]["tests"], 1)
                    if isinstance(row, dict) and "expect_json" in row]


def _select_test(path, rows, name):
    matches = [entry for entry in rows if name is None or entry[1].get("name") == name]
    if len(matches) != 1:
        if name is None:
            raise ValueError(f"{path}: требуется один JSON-тест, при нескольких укажите --test")
        raise ValueError(f"{path}: имя {name} должно однозначно указывать на JSON-тест")
    index, row = matches[0]
    if not all(isinstance(row.get(key), str) and row[key] for key in ("name", "command")):
        raise ValueError(f"{path}: у JSON-теста отсутствует имя или команда")
    return index, row


def _read_result(report_path, report, index, test):
    result = test.get("structured")
    if (not isinstance(result, dict) or result.get("status") not in (PASSED, FAILED)
            or test.get("operation_status") != PASSED):
        raise ValueError(f"{report_path}: у теста {test['name']} нет завершённого JSON-результата")
    evidence = result.get("result")
    relative = f"structured/test-{index:04d}.actual.json"
    if (not isinstance(evidence, dict) or evidence.get("path") != relative
            or evidence.get("run_id") != report["run_id"] or evidence.get("operation") != test["command"]
            or evidence.get("complete") is not True or evidence.get("sha256_matches") is not True):
        raise ValueError(f"{report_path}: ссылка на JSON-результат теста {test['name']} не подтверждена")
    path = (report_path.parent / relative).resolve(strict=True)
    if not path.is_relative_to(report_path.parent) or not path.is_file():
        raise ValueError(f"{report_path}: JSON-результат должен быть файлом внутри каталога прогона")
    with path.open("rb") as stream:
        data = stream.read(structured77.MAX_BYTES + 1)
    if len(data) > structured77.MAX_BYTES:
        raise ValueError(f"{path}: JSON-результат превышает 1 MiB")
    digest = sha256_bytes(data)
    if evidence.get("size_bytes") != len(data) or evidence.get("sha256") != digest:
        raise ValueError(f"{path}: размер или SHA-256 расходится с отчётом")
    try:
        value = structured77.parse(data.decode("utf-8"))
    except ValueError as exc:
        raise ValueError(f"{path}: некорректный JSON-результат: {exc}") from exc
    return value, {"report": str(report_path), "run_id": report["run_id"], "run_status": report["status"],
                   "result": relative, "sha256": digest}


def _difference(row):
    difference = {key: row[key] for key in ("path", "label", "code")}
    for original, renamed in (("expected", "before"), ("actual", "after")):
        for suffix in ("", "_present", "_type", "_truncated"):
            if original + suffix in row:
                difference[renamed + suffix] = row[original + suffix]
    return difference


def compare_runs(before_path, after_path, *, test_name=None):
    before_path, after_path = (Path(path).resolve() for path in (before_path, after_path))
    before, before_rows = _read_run(before_path)
    after, after_rows = _read_run(after_path)
    before_index, before_test = _select_test(before_path, before_rows, test_name)
    after_index, after_test = _select_test(after_path, after_rows, test_name)
    project_id = before["inputs"]["project_id"]
    if (project_id != after["inputs"]["project_id"] or before_test["name"] != after_test["name"]
            or before_test["command"] != after_test["command"]):
        raise ValueError("В обоих отчётах должны совпадать проект, имя теста и команда")
    first, first_evidence = _read_result(before_path, before, before_index, before_test)
    second, second_evidence = _read_result(after_path, after, after_index, after_test)
    labels = before_test.get("json_labels", {})
    if not isinstance(labels, dict) or not all(isinstance(label, str) for label in labels.values()):
        raise ValueError(f"{before_path}: недопустимые подписи JSON Pointer")
    comparison = structured77.compare(first, second, labels)
    comparison["differences"] = [_difference(row) for row in comparison["differences"]]
    return {"schema_version": 1, "tool": "harness77", "operation": "run-diff",
            "project_id": project_id, "test": before_test["name"], "command": before_test["command"],
            "before": first_evidence, "after": second_evidence, **comparison}


def _text_value(row, side):
    if not row[side + "_present"]:
        return "отсутствует"
    value = json.dumps(row[side], ensure_ascii=False)
    return value if len(value) <= 200 else value[:200] + "…"


def _text(report):
    yield f"{report['project_id']} / {report['test']}"
    for row in report["differences"]:
        path = row["path"] or "/"
        label = path if row["label"] == path else f"{path} ({row['label']})"
        yield f"{label}: {_text_value(row, 'before')} → {_text_value(row, 'after')}"
    suffix = f", показано {len(report['differences'])}" if report["differences_truncated"] else ""
    yield f"Расхождений: {report['difference_count']}{suffix}."


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 run-diff", allow_abbrev=False,
                                     description="Сравнивает сохранённые JSON-результаты одного теста.")
    parser.add_argument("before", type=Path, help="run.json исходного прогона")
    parser.add_argument("after", type=Path, help="run.json повторного прогона")
    parser.add_argument("--test", help="Имя теста, если в отчёте несколько JSON-тестов")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        report = compare_runs(args.before, args.after, test_name=args.test)
    except (OSError, ValueError, RuntimeError) as exc:
        error = {"schema_version": 1, "tool": "harness77", "operation": "run-diff", "status": BLOCKED,
                 "error": str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == "json" else f"run-diff: {exc}", file=sys.stderr)
        return exit_code(BLOCKED)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == "json" else "\n".join(_text(report)))
    return exit_code(report["status"])
