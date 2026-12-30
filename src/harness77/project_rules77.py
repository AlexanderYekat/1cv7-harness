"""Local project decisions backed by a named, verified run expectation."""

import argparse
import json
import os
from pathlib import Path
import re
import tempfile

from . import config77, project_status77, run_status77
from .history_inputs77 import digest


FILE = ".harness77/rules.json"
FIELDS = {"id", "scope", "decision", "reason", "example", "test", "expected"}


def _validate(rule):
    if (not isinstance(rule, dict) or set(rule) != FIELDS
            or not all(isinstance(v, str) and v.strip() and len(v) <= 2048 for v in rule.values())
            or not re.fullmatch(r"[\w-]{1,80}", rule["id"])):
        raise ValueError("Нужны непустые поля " + ", ".join(sorted(FIELDS)))


def _load(root):
    # The registry contains no commands or paths to execute. Resolve the test
    # through the live project binding, never through a path in a rule.
    try:
        with project_status77._project_root(root) as directory:
            _, local = project_status77._connection(directory, None)
            if "project" not in local.data["bindings"]:
                raise ValueError("Для правил нужна привязка проекта и стенда")
            stand_file = project_status77._bound_file(local, "stand").resolve(strict=True)
            snapshot = directory.inputs.profile(stand_file)
            load = project_status77._bind(config77.load_stand, _load_toml=lambda parsed: parsed)
            directory.inputs.protect(load(snapshot), snapshot[0]["stand"]["base"])
            profile = project_status77._bound_file(local, "project").resolve(strict=True)
            relative = profile.relative_to(directory).as_posix()
            stand = stand_file.relative_to(directory).as_posix()
            identity = digest([os.path.normcase(str(root)), relative])
            registry = directory / FILE
            if not registry.exists():
                return {"schema_version": 1, "binding": identity, "profile": relative, "rules": {}}, stand
            data = run_status77._json(registry)
    except (project_status77.ConnectionBlocked, project_status77._UnsafePath, KeyError) as error:
        raise ValueError("Не удалось подтвердить подключение проекта или файл правил") from error
    if (not isinstance(data, dict) or data.get("schema_version") != 1
            or data.get("binding") != identity or data.get("profile") != relative):
        raise ValueError("Правила другого проекта требуют отдельного подтверждения")
    if not isinstance(data.get("rules"), dict):
        raise ValueError("Повреждён список правил")
    return data, stand


def _proof(root, run_id, local, rule):
    activation = str(root / ".harness77/config.json") if local else None
    status, report, _ = run_status77.read_run(root, run_id, activation=activation)
    if status["freshness"] == "stale":
        return None, "inputs_changed"
    if (not report or status["result"] != "passed" or status["tests"] != "passed"
            or status["freshness"] != "inputs_match"
            or status["cleanup"]["status"] not in ("verified", "not_applicable")
            or not status["input_version"]["project_sha256"]):
        return None, status["code"] or "run_unconfirmed"
    tests = [t for t in report["inputs"]["tests"] if t["name"] == rule["test"]]
    if len(tests) != 1 or tests[0]["expect"] != "passed" or tests[0].get("expect_value") != rule["expected"]:
        return None, "test_mismatch"
    return {"run_id": run_id, "local": local, "project": report["inputs"]["project_id"],
            "input_version": status["input_version"], "platform_checked": status["platform_checked"],
            "backend": status["backend"], "rule_sha256": digest(rule)}, None


def record(root, rule, run_id, *, local=False, replace=False):
    _validate(rule)
    data, _ = _load(root)
    if rule["id"] in data["rules"] and not replace:
        raise ValueError("Правило уже есть. Для нового подтверждения укажите --replace")
    proof, issue = _proof(root, run_id, local, rule)
    if issue:
        raise ValueError(f"Нужно повторить проверку {rule['test']} ({issue})")
    data["rules"][rule["id"]] = {"rule": rule, "evidence": proof}
    target = root / FILE
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def inspect(root):
    """Read-only, including for handoff. Never run the linked test implicitly."""
    result = {"schema_version": 1, "operation": "project-rules", "launch_performed": False, "rules": []}
    try:
        data, stand = _load(root)
        result["stand"] = stand
        for name, entry in data["rules"].items():
            rule, proof = entry["rule"], entry["evidence"]
            _validate(rule)
            if (rule["id"] != name or not isinstance(proof, dict) or type(proof["local"]) is not bool
                    or not run_status77._valid_id(proof["run_id"])):
                raise ValueError("Повреждено основание правила")
            now, reason = _proof(root, proof["run_id"], proof["local"], rule)
            valid = now == proof
            result["rules"].append({**rule, "profile": data["profile"], "evidence": proof,
                                    "applicable": valid, "reason_to_recheck": None if valid else
                                    reason or "evidence_changed"})
        result["status"] = ("empty" if not result["rules"] else
                            "current" if all(r["applicable"] for r in result["rules"]) else "recheck")
    except (OSError, ValueError, TypeError, KeyError) as error:
        result.update(status="blocked", reason=str(error), rules=[])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 project-rules", allow_abbrev=False)
    parser.add_argument("--directory", type=Path, default=Path.cwd())
    parser.add_argument("--record", type=Path, help="JSON с правилом и ожидаемым результатом именованного теста")
    parser.add_argument("--run-id")
    parser.add_argument("--replace", action="store_true", help="Явно подтвердить новую версию правила")
    args = parser.parse_args(argv)
    root = args.directory.resolve()
    try:
        if args.record:
            if not args.run_id:
                raise ValueError("Для записи нужен --run-id")
            rule = json.loads(args.record.read_text(encoding="utf-8"))
            record(root, rule, args.run_id, local=bool(os.environ.get("HARNESS77_LOCAL_CONFIG")),
                   replace=args.replace)
        elif args.run_id or args.replace:
            raise ValueError("Укажите --record")
        result = inspect(root)
    except (OSError, ValueError) as error:
        result = {"operation": "project-rules", "status": "blocked", "reason": str(error), "launch_performed": False}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"current": 0, "empty": 0, "recheck": 1, "blocked": 2}[result["status"]]
