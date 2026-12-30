"""Record two native document-form-cycle runs and check a third against them."""

import argparse
from copy import deepcopy
import json
import os
from pathlib import Path

from . import run_status77
from .history77 import hash_value
from .history_inputs77 import digest


FORM = "Документ.ГотоваяПродукция"
FIELDS = ("Количество", "Стоимость", "Сумма")
POLICY = {
    "case": "document-form-cycle/033",
    "volatile": ["run_id", "started_at", "duration_s", "reopened_hwnd"],
    "allowed_business_changes": [],
}


def _require(condition, check):
    if not condition:
        raise ValueError("Не удалось проверить " + check)


def _one(items, check):
    found = list(items)
    _require(len(found) == 1, check)
    return found[0]


def _observations(protocol):
    ops = protocol["operations"]
    steps = _one((op for op in ops if op["name"] == "result"), "протокол шагов формы")["steps"]
    _require(all(s["status"] == "passed" and not s.get("issue") for s in steps), "выполнение шагов формы")
    index = _one((i for i, step in enumerate(steps) if step["kind"] == "reopen"), "повторное открытие")
    opening = steps[index]
    _require([(s["kind"], s["target"]) for s in steps[index-3:index]] == [
        ("click", "Записать"), ("click", "ОК"), ("dialog", "Провести документ?")]
        and steps[index-1]["button"] == "Да", "запись и проведение документа")
    trip = opening["round_trip"]
    _require(opening["closed_before_reopen"] is True and opening["reopened"]["found"] is True
             and trip["reopen_return"] == trip["reopen_same"] == "1", "открытие по той же ссылке")
    after = steps[index+1:]

    def step(kind, target, row=None):
        return _one((s for s in after if s["kind"] == kind and s["target"] == target and s.get("row") == row),
                    f"после открытия {kind} {target}" + (f", строка {row}" if row else ""))

    def reading(kind, target, key, row=None):
        value = (step(kind, target, row).get("round_trip") or {}).get(key)
        _require(isinstance(value, str) and value.strip(), f"поле {target}" +
                 (f", строка {row}" if row else " после открытия"))
        return value

    comment = reading("value", "Комментарий", "value")
    count = (step("rows", 2).get("round_trip") or {}).get("rows")
    _require(count == 2 and (step("check", "Комментарий").get("state") or {}).get("text", "").strip() == comment,
             "комментарий и две строки")
    values = {"Комментарий": comment, "Строк": count, "Итого": reading("total", "Сумма", "total")}
    for row in range(1, count + 1):
        for field in FIELDS:
            values[f"Строка[{row}].{field}"] = reading("value", field, "value", row)
    # verify is a separate read of the saved document and the accounting entries.
    saved = _one((op for op in ops if op["name"] == "verify"), "независимое чтение документа")
    _require(isinstance(saved.get("value"), str), "результат независимого чтения документа")
    parts = saved["value"].split("|")
    _require(len(parts) == 7 and parts[0] == parts[4] == "1" and parts[1] == comment
             and parts[2] == parts[5] == "2", "проведение, ссылки, комментарий и число проводок")
    rows = parts[3].split(";")
    entries = parts[6].split(";")
    _require(len(rows) == len(entries) == 3 and rows[-1] == entries[-1] == "", "состав документа и проводок")
    for row in range(1, count + 1):
        cells = [values[f"Строка[{row}].{field}"] for field in FIELDS]
        _require(rows[row-1].split(":") == cells and entries[row-1], f"сохранённые данные строки {row}")
        values[f"Проводка[{row}]"] = entries[row-1]
    return values, opening["reopened"]["parent"]["hwnd"]


def snapshot(root, run_id, *, activation=None):
    status, report, protocol = run_status77.read_run(root, run_id, activation=activation)
    _require(report and protocol and status["status"] == "completed" and status["backend"] == "native"
             and status["one_c_started"] is True and status["platform_checked"] is True,
             f"нативный протокол и повторное открытие для {run_id} ({status['code'] or status['status']})")
    _require(status["result"] == status["tests"] == "passed", f"прикладной результат {run_id}")
    cleanup = status["cleanup"]
    _require(cleanup["status"] == "verified" and all(cleanup[k] is True for k in (
        "copy_removed", "lock_released", "others_preserved", "source_unchanged")), "очистку копии и сеанса")
    version = status["input_version"]
    _require(status["freshness"] == "inputs_match" and all(hash_value(version[key]) for key in (
        "project_sha256", "stand_sha256", "profile_sha256", "stand_profile_sha256", "template_sha256",
        "source_sha256")), "актуальность входов и версию стенда")
    params = report["inputs"]["parameters"]
    _require(params.get("form_object") == FORM and params.get("fixture_setup") and params.get("fixture_verify"),
             "сценарий подготовки и чтения " + FORM)
    values, hwnd = _observations(protocol)
    return {"run_id": run_id, "started_at": report["started_at"], "duration_s": report["duration_s"],
            "reopened_hwnd": hwnd, "input_version": dict(version), "project_id": report["inputs"]["project_id"],
            "platform_version": report["platform"]["platform_version"], "platform_checked": True,
            "result": status["result"], "cleanup": cleanup["status"], "form": FORM, "values": values,
            "deadlines": report["deadlines"], "wait_for_copy": report["comparison"]["wait_for_copy"],
            "ert_sha256": report["artifact"]["sha256"], "md_sha256": report["configuration"]["sha256"]}


def baseline(first, repeat):
    _require(first["run_id"] != repeat["run_id"], "повтор на отдельной копии, совпали номера запусков")
    for key in first.keys() | repeat.keys():
        if key not in POLICY["volatile"]:
            _require(first[key] == repeat[key], "повторяемость " + key)
    changed = [key for key in POLICY["volatile"] if first[key] != repeat[key]]
    return {"schema_version": 1, "policy": deepcopy(POLICY), "observed_changes": changed, "runs": [first, repeat]}


def compare(reference, candidate):
    first, repeat = reference["runs"]
    _require(reference == baseline(first, repeat), "согласованность эталона и условий сравнения")
    _require(candidate["run_id"] not in (first["run_id"], repeat["run_id"]), "отдельный контрольный запуск")
    for key in ("platform_version", "form", "project_id", "deadlines", "wait_for_copy"):
        _require(first[key] == candidate[key], "сопоставимость " + key)
    for key in ("stand_sha256", "harness77_version"):
        _require(first["input_version"][key] == candidate["input_version"][key], "сопоставимость " + key)
    expected, actual = first["values"], candidate["values"]
    _require(expected.keys() == actual.keys(), "полноту набора полей после открытия")
    return [{"field": key, "before": value, "after": actual[key]}
            for key, value in expected.items() if value != actual[key]]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 behavior-baseline", allow_abbrev=False)
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    parser.add_argument("--baseline", type=Path, required=True, help="Эталон проверяющего за пределами проекта")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--record", nargs=2, metavar=("FIRST", "REPEAT"))
    modes.add_argument("--compare", metavar="RUN_ID")
    args = parser.parse_args(argv)
    try:
        root = args.directory.resolve(strict=True)
        path = args.baseline.resolve()
        _require(not path.is_relative_to(root), "отделение эталона от проекта")

        def read(run_id):
            return snapshot(root, run_id, activation=os.environ.get("HARNESS77_LOCAL_CONFIG"))

        if args.record:
            reference = baseline(*(read(run_id) for run_id in args.record))
            data = dict(reference, sha256=digest(reference))
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            result = {"status": "passed", "baseline": str(path), **data}
        else:
            reference = json.loads(path.read_text(encoding="utf-8"))
            sha = reference.pop("sha256")
            _require(sha == digest(reference), "контрольную сумму эталона")
            candidate = read(args.compare)
            differences = compare(reference, candidate)
            result = {"status": "failed" if differences else "passed", "candidate": candidate,
                      "baseline_sha256": sha, "differences": differences}
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError) as error:
        result = {"status": "blocked", "reason": f"{type(error).__name__}: {error}"}
    print(json.dumps(dict(operation="behavior-baseline", launch_performed=False, **result),
                     ensure_ascii=False, indent=2))
    return {"passed": 0, "failed": 1, "blocked": 2}[result["status"]]
