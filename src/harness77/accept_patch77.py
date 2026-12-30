"""Owner-side review of a single UTF-8 module edit on fresh native copies."""

import argparse
import json
from pathlib import Path
import uuid

from . import __version__, config77, history_inputs77, project_status77 as paths, run77, run_status77
from .report77 import BLOCKED, FAILED, PASSED, atomic_json, exit_code, sha256_bytes, sha256_file


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _json_file(path, pin):
    # Read once. Never let an agent-supplied name select a file or an output path.
    with paths._project_root(path.absolute().parent) as parent:
        raw = parent.inputs.read(parent / path.name, limit=(1 << 20) + 1)
    _require(len(raw) <= 1 << 20 and sha256_bytes(raw) == pin.lower(), "Не совпала контрольная сумма " + path.name)
    data = run_status77._parse(raw)
    _require(isinstance(data, dict), "Нужен объект JSON")
    return data


def _snapshot(root):
    files = {}

    def visit(folder):
        for path in folder.iterdir():
            paths._check_name(path.name)
            paths._check_entry(path.lstat())
            if path.is_dir():
                visit(path)
            else:
                files[path.relative_to(root).as_posix()] = history_inputs77._file(path)

    paths._check_entry(root.lstat())
    visit(root)
    return files


def _project_files(project, root, module):
    _require(project.configuration and not project.keep_copy and not (
        project.visual or project.print_forms or project.globals or project.form or project.metadata
        or project.fixture_files or project.json_files), "Нужны встроенные тесты и одноразовая копия с модулем MD")
    _require(any(t["command"] == "verify" and t["expect"] == PASSED and "expect_value" in t
                 for t in project.tests), "Нет независимого чтения с ожиданием")
    _require((root / module).is_relative_to(project.configuration) and project.configuration != root
             and ".." not in project.configuration.parts,
             "Модуль вне каталога конфигурации")
    names = []
    for path in (project.template, project.source):
        name = path.relative_to(root).as_posix()
        _require(".." not in path.parts and not path.is_relative_to(project.configuration),
                 "Внешний вход проекта")
        names.append(name)
    return names


def seal(reference, cases, module, line, plan):
    root = reference.resolve(strict=True)
    files = _snapshot(root)
    _require(not plan.resolve().is_relative_to(root), "Сохраните план вне эталона")
    _require(module in files and module.endswith(".1s") and "stand.toml" in files, "Нет модуля или стенда")
    _require(1 <= line <= len((root / module).read_bytes().decode("utf-8").split("\n")), "Нет разрешённой строки")
    _require(cases and len(set(cases)) == len(cases), "Укажите разные профили")
    stand = config77.load_stand(root / "stand.toml")
    _require(stand.backend == "native" and stand.copy_path and stand.pinned.get("1Cv7.MD"),
             "Нужен нативный стенд с закреплённым MD и копией")
    for base in (stand.base, stand.copy_path):
        _require(not root.is_relative_to(base.resolve()) and not plan.resolve().is_relative_to(base.resolve()),
                 "План или эталон внутри базы")
    names = {"stand.toml", module}
    profiles = {}
    for case in cases:
        _require(case in files and "/" not in case and case.endswith(".toml") and case != "stand.toml",
                 "Нужен профиль в корне эталона")
        project = config77.load_project(root / case)
        config77.resolve_deadlines(project, stand)
        inputs = _project_files(project, root, module)
        _require(len(set(inputs)) == 2 and not set(inputs).intersection([*cases, "stand.toml", module]),
                 "Используйте отдельные шаблон и исходник")
        names.update([case, *inputs])
        profiles[case] = inputs
    _require(names == files.keys(), "Посторонние или отсутствующие файлы в эталоне")
    data = {"schema_version": 1, "version": __version__, "root": str(root), "files": files,
            "profiles": profiles, "module": module, "line": line,
            "stand_sha256": history_inputs77.stand_digest(stand)}
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with plan.open("xb") as out:
        out.write(raw)
    return {"pin": sha256_bytes(raw), "module_sha256": files[module], "stand_sha256": data["stand_sha256"]}


def apply_edit(plan, original, patch):
    module = plan["module"]
    _require(isinstance(patch, dict) and patch.keys() == {"file", "sha256", "old", "new"}
             and patch["file"] == module and patch["sha256"] == plan["files"][module] == sha256_bytes(original),
             "Не разрешён файл, версия или состав правки")
    old, new = patch["old"], patch["new"]
    _require(all(isinstance(s, str) and s.strip() and s.splitlines() == [s] and "\0" not in s for s in (old, new))
             and old != new, "Нужна одна непустая замена в строке модуля")
    lines = original.decode("utf-8").split("\n")
    index = plan["line"] - 1
    _require(lines[index].count(old) == 1, "Не найдено единственное совпадение в разрешённой строке")
    new.encode("cp1251")
    lines[index] = lines[index].replace(old, new)
    return "\n".join(lines).encode("utf-8")


def _stage(plan, case, destination, patch):
    root = Path(plan["root"])
    destination.mkdir()
    expected = {}
    for name in (*plan["profiles"][case], plan["module"], "stand.toml", case):
        data = (root / name).read_bytes()
        _require(sha256_bytes(data) == plan["files"][name], "Изменён вход " + name)
        if name == plan["module"] and patch is not None:
            data = apply_edit(plan, data, patch)
        relative = "project.toml" if name == case else name
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(data)
        expected[relative] = sha256_bytes(data)
    _require(_snapshot(destination) == expected, "Изменился состав копии")
    return expected


def _verify(folder, run_id, issued, project_hash, stand_hash):
    status, saved, protocol = run_status77.read_review_run(folder, run_id)
    _require(saved and protocol and status["status"] == "completed" and status["backend"] == "native"
             and status["run_id"] == saved["run_id"] == run_id and status["one_c_started"] is True
             and status["platform_checked"] is True and history_inputs77.digest(saved) == history_inputs77.digest(issued),
             "Нет подтверждённого протокола нового запуска")
    version = status["input_version"]
    _require(status["freshness"] == "inputs_match" and version["project_sha256"] == project_hash
             and version["stand_sha256"] == stand_hash, "Версия входов не подтверждена")
    cleanup = status["cleanup"]
    _require(cleanup["status"] == "verified" and all(cleanup[k] is True for k in (
        "copy_removed", "lock_released", "source_unchanged", "others_preserved")), "Не подтверждена очистка копии")
    _require(status["result"] in (PASSED, FAILED) and status["tests"] in (PASSED, FAILED),
             "Не подтверждён прикладной результат")
    tests = next(stage for stage in saved["stages"] if stage["stage"] == "tests")["tests"]
    return {"status": status["result"], "platform_checked": True, "cleanup": cleanup["status"],
            "project_sha256": project_hash, "md_sha256": saved["configuration"]["sha256"],
            "protocol_sha256": saved["platform_protocol"]["sha256"],
            "failed_tests": [test["name"] for test in tests if not test["expectation_met"]],
            "readings": [{"name": test["name"], "expected": test["expect_value"], "actual": test.get("value")}
                         for test in tests if test["command"] == "verify" and "expect_value" in test]}


def check(args, result):
    plan = _json_file(args.plan, args.pin)
    _require(plan["schema_version"] == 1 and plan["version"] == __version__ and plan["profiles"],
             "Неверная версия плана или нет сценариев")
    root, output = Path(plan["root"]), args.output.resolve()
    _require(not output.is_relative_to(root) and _snapshot(root) == plan["files"], "Эталон изменён или пересекается с выходом")
    patch = None
    if not args.before:
        _require(args.patch_sha256, "Укажите SHA-256 проверенной правки")
        patch = _json_file(args.patch, args.patch_sha256)
    else:
        _require(not args.patch_sha256, "Лишний хеш без правки")
    stand = config77.load_stand(root / "stand.toml")
    _require(not any(output.is_relative_to(p.resolve()) for p in (stand.base, stand.copy_path)),
             "Результаты внутри базы или копии")
    output.mkdir(parents=True)
    result.update(pin=args.pin, patch_sha256=args.patch_sha256, before=args.before,
                  stand_sha256=plan["stand_sha256"], cases=[])
    for index, case in enumerate(plan["profiles"], 1):
        folder = output / str(index)
        result["stage"] = "copy"
        expected = _stage(plan, case, folder, patch)
        project = config77.load_project(folder / "project.toml")
        stand = config77.load_stand(folder / "stand.toml")
        _project_files(project, folder, plan["module"])
        project_hash = history_inputs77.project_digest(project)
        _require(history_inputs77.stand_digest(stand) == plan["stand_sha256"], "Стенд изменён")
        run_id = str(uuid.uuid4())
        row = {"case": case, "run_id": run_id, "status": BLOCKED, "module_sha256": expected[plan["module"]],
               "report": f"{index}/runs/{run_id}/run.json"}
        result["cases"].append(row)
        result["stage"] = "run"
        issued = run77.execute(project, stand, config77.resolve_deadlines(project, stand),
                               output_root=folder / "runs", run_id=run_id)
        _require(issued["status"] != BLOCKED, issued.get("reason") or "Запуск заблокирован")
        result["stage"] = "evidence"
        verified = _verify(folder, run_id, issued, project_hash, plan["stand_sha256"])
        _require(all(sha256_file(folder / key) == value for key, value in expected.items())
                 and _snapshot(root) == plan["files"] and history_inputs77.stand_digest(stand) == plan["stand_sha256"],
                 "Входы изменились во время проверки")
        row.update(verified)
    result.update(stage="complete", status=FAILED if any(c["status"] == FAILED for c in result["cases"]) else PASSED)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 accept-patch", allow_abbrev=False, description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    record = modes.add_parser("seal", allow_abbrev=False)
    record.add_argument("--reference", type=Path, required=True)
    record.add_argument("--case", action="append", required=True)
    record.add_argument("--module", required=True)
    record.add_argument("--line", required=True, type=int)
    record.add_argument("--plan", type=Path, required=True)
    run = modes.add_parser("check", allow_abbrev=False)
    run.add_argument("--plan", type=Path, required=True)
    run.add_argument("--pin", required=True, help="SHA-256 плана из seal")
    run.add_argument("--output", type=Path, required=True)
    choice = run.add_mutually_exclusive_group(required=True)
    choice.add_argument("--before", action="store_true")
    choice.add_argument("--patch", type=Path)
    run.add_argument("--patch-sha256")
    args = parser.parse_args(argv)
    result = {"schema_version": 1, "operation": "accept-patch", "version": __version__, "stage": args.mode}
    try:
        if args.mode == "seal":
            result.update(seal(args.reference, args.case, args.module, args.line, args.plan), status=PASSED)
        else:
            check(args, result)
    except (ValueError, OSError, LookupError, TypeError, AttributeError, RuntimeError, StopIteration,
            paths.ConnectionBlocked, paths._UnsafePath) as error:
        result.update(status=BLOCKED, reason=str(error) or type(error).__name__)
    if "cases" in result:  # The output directory was reserved exclusively by this invocation.
        try:
            atomic_json(args.output / "review.json", result)
        except OSError as error:
            result.update(status=BLOCKED, stage="report", reason=str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return exit_code(result["status"])
