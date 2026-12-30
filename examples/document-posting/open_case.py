"""Export the public training case only, without profiles, logs or local paths."""

import argparse
import json
from pathlib import Path
import re

from harness77.report77 import sha256_bytes
from harness77.run_status77 import read_review_run


MODULE = "md/Документ/ГотоваяПродукция/МодульДокумента.1s"


def export(before, destination):
    result = json.loads((before / "review.json").read_bytes())
    case = result["cases"][0]
    if not (result["before"] is True and case["case"] == "visible.toml" and case["status"] == "failed"):
        raise ValueError("Нужна исходная ошибка открытого документа")
    folder = before.resolve(strict=True) / "1"
    status, report, _ = read_review_run(folder, case["run_id"])
    module = (folder / MODULE).read_bytes()
    if not (status["result"] == status["tests"] == "failed" and status["platform_checked"] is True
            and status["freshness"] == "inputs_match" and status["cleanup"]["status"] == "verified"
            and report["inputs"]["project_id"] == "posting-1" and sha256_bytes(module) == case["module_sha256"]):
        raise ValueError("Не подтверждены открытый профиль, модуль и результат")
    tests = next(stage["tests"] for stage in report["stages"] if stage["stage"] == "tests")
    failed = [test for test in tests if not test["expectation_met"]]
    if len(failed) != 1 or failed[0]["name"] != "persisted-entries" or failed[0]["command"] != "verify":
        raise ValueError("Нужна ошибка независимого чтения проводок")
    test = failed[0]
    values = {"expected": test["expect_value"], "actual": test["value"]}
    if not all(re.fullmatch(r"1\|2\|1\|(?:[0-9]+>[0-9]+:[0-9]+:[0-9]+;){2}", v) for v in values.values()):
        raise ValueError("Неизвестный формат результата")
    delivery = {"file": MODULE, "sha256": case["module_sha256"], "run_id": status["run_id"],
                "test": test["name"], "format": "проведён|число проводок|ссылки верны|Дт>Кт:количество:сумма;", **values}
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "module.1s").write_bytes(module)
    (destination / "failure.json").write_text(json.dumps(delivery, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--before", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    export(args.before, args.output)
