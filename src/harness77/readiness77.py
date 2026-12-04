"""Score a three-stage consumer assessment using the bundled 1C 7.7 profile."""

import argparse
import hashlib
from importlib.resources import files
import json
import math
from pathlib import Path
import re
import sys
import tomllib
from urllib.parse import urlsplit

from . import __version__


PHASES = ("baseline", "stock", "configured")
STATUSES = ("passed", "failed", "no_data")
PROFILE_FILE = "readiness77_profile.json"
TEMPLATE_DIR = "readiness77_templates"


def load_profile():
    return json.loads(files("harness77").joinpath(PROFILE_FILE).read_text(encoding="utf-8"))


def _table(value, name, required=(), allowed=()):
    if not isinstance(value, dict):
        raise ValueError(f"{name}: expected a table")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(allowed)
    if missing or unknown:
        raise ValueError(f"{name}: missing {sorted(missing)}, unknown {sorted(unknown)}")
    return value


def _string(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}: expected a non-empty string")
    return value


def _choice(value, name, choices):
    if value not in choices:
        raise ValueError(f"{name}: expected one of {', '.join(choices)}")
    return value


def _sha256(path):
    with path.open("rb") as entry:
        return hashlib.file_digest(entry, "sha256").hexdigest()


def _link(base, reference, name, *, digest=True):
    link = _string(reference, f"{name}.link")
    if link.startswith("https://"):
        parsed = urlsplit(link)
        if not parsed.hostname or parsed.username is not None:
            raise ValueError(f"{name}.link: expected an HTTPS link without credentials")
        return {"link": link, "availability": "external"}
    if "://" in link:
        raise ValueError(f"{name}.link: expected a file path or an HTTPS link")
    path = base / link
    try:
        if not path.is_file():
            return {"link": link, "availability": "missing"}
        evidence = {"link": link, "availability": "local"}
        if digest:
            evidence["sha256"] = _sha256(path)
        return evidence
    except OSError:
        return {"link": link, "availability": "unreadable"}


def _provenance(row, name, base, package_version, *, digest=True):
    command = _string(row["command"], f"{name}.command")
    version = _string(row.get("package_version", package_version), f"{name}.package_version")
    return {"command": command, "package_version": version, **_link(base, row["link"], name, digest=digest)}


def _pointer(value, pointer):
    if pointer == "":
        return value
    for token in pointer[1:].split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            value = value[int(key)]
        elif isinstance(value, dict):
            value = value[key]
        else:
            raise KeyError(key)
    return value


def _check(row, name, base, version):
    _table(row, name, allowed=("status", "reason", "command", "link", "package_version", "pointer", "equals"))
    reason = _string(row["reason"], f"{name}.reason") if "reason" in row else None
    comparison = "pointer" in row or "equals" in row
    if comparison:
        pointer = row.get("pointer")
        if ("status" in row or not isinstance(pointer, str) or (pointer and not pointer.startswith("/"))
                or re.search(r"~(?![01])", pointer) or "equals" not in row):
            raise ValueError(f"{name}: JSON checks need a valid pointer and equals, without status")
        if type(row["equals"]) not in (str, bool, int, float):
            raise ValueError(f"{name}.equals: expected a JSON scalar")
        if type(row["equals"]) is float and not math.isfinite(row["equals"]):
            raise ValueError(f"{name}.equals: expected a finite JSON number")
    else:
        status = _choice(row.get("status"), f"{name}.status", STATUSES)
        if status != "passed" and reason is None:
            raise ValueError(f"{name}.reason: required for {status}")
        if status == "no_data" and not ({"command", "link", "package_version"} & row.keys()):
            return {"status": status, "reason": reason, "evidence": None}
    if not {"command", "link"} <= row.keys():
        raise ValueError(f"{name}: command and link are required for evidence")
    evidence = _provenance(row, name, base, version, digest=not comparison)
    availability = evidence["availability"]
    if availability in ("missing", "unreadable"):
        return {"status": "no_data", "reason": "Файл свидетельства недоступен.", "evidence": evidence}
    if comparison:
        evidence.update(pointer=pointer, equals=row["equals"])
        if availability != "local":
            raise ValueError(f"{name}: JSON evidence must be a local file")
        try:
            raw = (base / row["link"]).read_bytes()
            evidence["sha256"] = hashlib.sha256(raw).hexdigest()
            actual = _pointer(json.loads(raw.decode("utf-8")), pointer)
        except OSError:
            evidence["availability"] = "unreadable"
            return {"status": "no_data", "reason": "Файл свидетельства недоступен.", "evidence": evidence}
        except (ValueError, KeyError, IndexError, RecursionError) as error:
            return {"status": "no_data", "reason": f"Поле JSON недоступно ({type(error).__name__}).",
                    "evidence": evidence}
        expected = row["equals"]
        if (type(actual) not in (str, bool, int, float, type(None))
                or (type(actual) is float and not math.isfinite(actual))):
            return {"status": "no_data", "reason": "Ожидалось скалярное значение JSON.", "evidence": evidence}
        status = "passed" if type(actual) is type(expected) and actual == expected else "failed"
        evidence["actual"] = actual
        evidence["verification"] = "json"
        if status == "failed":
            reason = reason or "Значение поля JSON отличается от ожидаемого."
    else:
        evidence["verification"] = "attested"
    return {"status": status, "reason": reason, "evidence": evidence}


def _inputs(rows, base):
    if not isinstance(rows, list) or not rows:
        raise ValueError("project.inputs: at least one input snapshot is required")
    inputs = []
    for index, row in enumerate(rows):
        name = f"project.inputs[{index}]"
        _table(row, name, ("role", "path", "sha256"))
        role = _string(row["role"], f"{name}.role")
        path = _string(row["path"], f"{name}.path")
        digest = _string(row["sha256"], f"{name}.sha256")
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(f"{name}.sha256: expected lowercase SHA-256")
        snapshot = base / path
        if not snapshot.is_file() or _sha256(snapshot) != digest:
            raise ValueError(f"{name}: input snapshot is missing or differs from its SHA-256")
        inputs.append({"role": role, "path": path, "sha256": digest})
    return inputs


def _factory(row, name, base, version):
    if row is None:
        return {"status": "no_data", "reason": "Отчёт Factory не предоставлен."}
    _table(row, name, allowed=("level", "link", "reason"))
    if "level" not in row:
        return {"status": "no_data", "reason": _string(row.get("reason"), f"{name}.reason")}
    level = row["level"]
    if type(level) is not int or not 1 <= level <= 5 or "link" not in row:
        raise ValueError(f"{name}: expected a level from 1 to 5 and a report link")
    evidence = _provenance({**row, "command": "/readiness-report"}, name, base, version)
    if evidence["availability"] in ("missing", "unreadable"):
        return {"status": "no_data", "reason": "Файл отчёта Factory недоступен.", "evidence": evidence}
    return {"status": "reported", "level": level, "evidence": evidence}


def _score(profile, checks):
    levels = []
    reached = 1
    for level in profile["levels"]:
        states = [checks[criterion["id"]]["status"] for criterion in level["criteria"]]
        applicable = len(states) - states.count("not_applicable")
        passed = states.count("passed")
        threshold_met = passed * 100 >= applicable * profile["threshold_percent"] if applicable else None
        number = level["level"]
        if reached == number and threshold_met and number < len(profile["levels"]):
            reached += 1
        levels.append({"level": number, "name": level["name"], "passed": passed, "applicable": applicable,
                       "failed": states.count("failed"), "no_data": states.count("no_data"),
                       "not_applicable": states.count("not_applicable"), "threshold_met": threshold_met})
    gaps = [criterion["id"] for criterion in profile["levels"][reached - 1]["criteria"]
            if checks[criterion["id"]]["status"] in ("failed", "no_data")]
    return {"achieved_level": reached, "next_level": reached + 1 if reached < len(levels) else None,
            "next_level_gaps": gaps if reached < len(levels) else [], "levels": levels}


def _measure(row, project_revision, exclusions, profile, criteria, base):
    phase = row["id"]
    name = f"phases.{phase}"
    _table(row, name, ("id", "revision", "package_source"),
           ("package_version", "package_sha256", "action", "owner", "checks", "factory"))
    if row["revision"] != project_revision:
        raise ValueError(f"{name}.revision: differs from project.revision")
    source = _choice(row["package_source"], f"{name}.package_source", ("none", "published", "local_build"))
    if source == "none" and ({"package_version", "package_sha256"} & row.keys()):
        raise ValueError(f"{name}: omit package details when there is no package")
    version = "none" if source == "none" else _string(row.get("package_version"), f"{name}.package_version")
    package_digest = row.get("package_sha256")
    if package_digest is not None and not re.fullmatch(r"[0-9a-f]{64}", _string(package_digest, f"{name}.package_sha256")):
        raise ValueError(f"{name}.package_sha256: expected lowercase SHA-256")
    action = None
    if "action" in row:
        _table(row["action"], f"{name}.action", ("status", "command", "link"), ("reason",))
        result = _choice(row["action"]["status"], f"{name}.action.status", ("completed", "blocked", "not_attempted"))
        reason = row["action"].get("reason")
        if reason is not None or result != "completed":
            _string(reason, f"{name}.action.reason")
        action = {"status": result, "reason": reason, **_provenance(row["action"], f"{name}.action", base, version)}
    if phase == "stock" and (action is None or (source == "none" and action["status"] != "not_attempted")):
        raise ValueError(f"{name}: record the stock attempt, including its package version when attempted")

    owner = row.get("owner")
    if phase == "configured":
        _table(owner, f"{name}.owner", ("changes",), ("elapsed_minutes", "reason"))
        minutes = owner.get("elapsed_minutes")
        if minutes is not None and (type(minutes) not in (int, float) or not 0 <= minutes < float("inf")):
            raise ValueError(f"{name}.owner.elapsed_minutes: expected a finite non-negative number")
        if not isinstance(owner["changes"], list):
            raise ValueError(f"{name}.owner.changes: expected a list of changes")
        for change in owner["changes"]:
            _string(change, f"{name}.owner.changes")
        if "reason" in owner or not owner["changes"] or minutes is None:
            _string(owner.get("reason"), f"{name}.owner.reason")
    elif owner is not None:
        raise ValueError(f"{name}.owner: use in the configured phase")

    observations = _table(row.get("checks", {}), f"{name}.checks", allowed=criteria)
    checks = {}
    for criterion in criteria:
        if criterion in exclusions:
            if criterion in observations:
                raise ValueError(f"{name}.checks.{criterion}: already excluded for all phases")
            check = {"status": "not_applicable", "reason": exclusions[criterion], "evidence": None}
        elif criterion in observations:
            check = _check(observations[criterion], f"{name}.checks.{criterion}", base, version)
        else:
            check = {"status": "no_data", "reason": "Свидетельство не предоставлено.", "evidence": None}
        checks[criterion] = check
    return {"id": phase, "revision": project_revision, "package_source": source, "package_version": version,
            "package_sha256": package_digest,
            "action": action, "owner": owner, "factory": _factory(row.get("factory"), f"{name}.factory", base, version),
            "checks": checks, **_score(profile, checks)}


def _comparisons(measurements, criteria):
    ever_passed = set()
    comparisons = []
    for before, after in zip(measurements, measurements[1:]):
        ever_passed.update(criterion for criterion in criteria if before["checks"][criterion]["status"] == "passed")
        changes = []
        for criterion in criteria:
            old = before["checks"][criterion]
            new = after["checks"][criterion]
            if old["status"] == new["status"]:
                continue
            changes.append({"criterion": criterion, "before": old, "after": new,
                            "first_passed": new["status"] == "passed" and criterion not in ever_passed,
                            "regression": old["status"] == "passed" and new["status"] == "failed",
                            "evidence_lost": old["status"] == "passed" and new["status"] == "no_data"})
        action = after["action"]
        stock_change = after["id"] == "stock"
        attributable = (stock_change and action["status"] == "completed"
                        and action["availability"] in ("local", "external"))
        comparisons.append({"from": before["id"], "to": after["id"], "changes": changes,
                            "first_passes": [change["criterion"] for change in changes if change["first_passed"]],
                            "stock_package_gains": [change["criterion"] for change in changes if change["first_passed"]]
                            if attributable else [],
                            "regressions": [change["criterion"] for change in changes if change["regression"]],
                            "evidence_lost": [change["criterion"] for change in changes if change["evidence_lost"]]})
    return comparisons


def assess(path):
    profile = load_profile()
    criteria = [criterion["id"] for level in profile["levels"] for criterion in level["criteria"]]
    path = Path(path)
    with path.open("rb") as file:
        data = tomllib.load(file)
    _table(data, "readiness", ("schema_version", "profile_version", "project", "phases"), ("exclusions",))
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("readiness: schema_version = 1 is required")
    if type(data["profile_version"]) is not int or data["profile_version"] != profile["version"]:
        raise ValueError(f"readiness: profile_version = {profile['version']} is required")
    project = _table(data["project"], "project", ("id", "revision", "inputs"), ("repository",))
    for key in ("id", "revision", "repository"):
        if key in project:
            _string(project[key], f"project.{key}")
    project["inputs"] = _inputs(project["inputs"], path.parent)
    exclusions = _table(data.get("exclusions", {}), "exclusions", allowed=criteria)
    for criterion, reason in exclusions.items():
        _string(reason, f"exclusions.{criterion}")
    phases = data["phases"]
    if (not isinstance(phases, list) or not all(isinstance(row, dict) for row in phases)
            or tuple(row.get("id") for row in phases) != PHASES):
        raise ValueError("readiness: three ordered phases are required: baseline, stock, configured")
    measurements = [_measure(row, project["revision"], exclusions, profile, criteria, path.parent) for row in phases]
    return {"schema_version": 1, "tool": "harness77", "version": __version__, "operation": "readiness",
            "profile": profile, "project": project, "measurements": measurements,
            "stock_package_source": measurements[1]["package_source"],
            "comparisons": _comparisons(measurements, criteria)}


def _format_report(report):
    labels = {"baseline": "До подключения", "stock": "Штатное подключение", "configured": "После настройки"}
    lines = [f"{report['project']['id']} @ {report['project']['revision']}",
             f"Профиль 1С 7.7 v{report['profile']['version']}, порог {report['profile']['threshold_percent']}%"]
    for phase in report["measurements"]:
        lines.append(f"\n{labels[phase['id']]} · уровень {phase['achieved_level']} · "
                     f"пакет {phase['package_version']} ({phase['package_source']})")
        for level in phase["levels"]:
            counts = f"{level['passed']}/{level['applicable']}" if level["applicable"] else "без оценки"
            lines.append(f"  {level['level']} {level['name']} · {counts} · нет данных {level['no_data']}")
        if phase["next_level"] is not None:
            gaps = ", ".join(phase["next_level_gaps"]) or "нет применимых критериев"
            lines.append(f"  До уровня {phase['next_level']} · {gaps}")
        if phase["action"] is not None:
            action = phase["action"]
            lines.append(f"  {action['status']} · {action['command']} · {action['link']}")
            if action["reason"]:
                lines.append(f"  {action['reason']}")
        if phase["owner"] is not None:
            minutes = phase["owner"].get("elapsed_minutes")
            duration = f"{minutes} мин" if minutes is not None else "время не зафиксировано"
            lines.append(f"  Ручная настройка · {duration}")
            lines.extend(f"    {change}" for change in phase["owner"]["changes"])
            if phase["owner"].get("reason"):
                lines.append(f"    {phase['owner']['reason']}")
        factory = phase["factory"]
        if factory["status"] == "reported":
            lines.append(f"  Factory · уровень {factory['level']} · {factory['evidence']['link']}")
        else:
            lines.append(f"  Factory · нет данных · {factory['reason']}")
        for criterion, check in phase["checks"].items():
            line = f"  {criterion} · {check['status']}"
            if check["reason"]:
                line += f" · {check['reason']}"
            if check["evidence"]:
                evidence = check["evidence"]
                line += f" · {evidence['command']} · {evidence['package_version']} · {evidence['link']}"
            lines.append(line)
    for comparison in report["comparisons"]:
        lines.append(f"\n{labels[comparison['from']]} → {labels[comparison['to']]}")
        lines.append(f"  Впервые пройдены · {', '.join(comparison['first_passes']) or 'нет'}")
        if comparison["to"] == "stock":
            gains = ", ".join(comparison["stock_package_gains"]) or "нет подтверждённых"
            lines.append(f"  Вклад поставки ({report['stock_package_source']}) · {gains}")
        lines.append(f"  Регрессии · {', '.join(comparison['regressions']) or 'нет'}")
        lines.append(f"  Не подтверждены повторно · {', '.join(comparison['evidence_lost']) or 'нет'}")
    return "\n".join(lines) + "\n"


def _copy_templates(destination):
    source = files("harness77").joinpath(TEMPLATE_DIR)
    entries = {entry.name: entry.read_bytes() for entry in source.iterdir() if entry.is_file()}
    destination.mkdir()
    for name, contents in entries.items():
        with (destination / name).open("xb") as output:
            output.write(contents)
    return "\n".join(str(destination / name) for name in sorted(entries)) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 readiness", description="Assess a consumer using the 1C 7.7 profile")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("manifest", type=Path, nargs="?", help="TOML manifest of the three measurements")
    source.add_argument("--profile", action="store_true", help="print the versioned 1C 7.7 criteria in JSON")
    source.add_argument("--templates", type=Path, metavar="DIRECTORY", help="extract templates into a new directory")
    parser.add_argument("--format", choices=("text", "json"), default="text", help="assessment output format")
    parser.add_argument("--output", type=Path, help="write the report to a new file")
    args = parser.parse_args(argv)
    if args.templates is not None and args.output is not None:
        parser.error("--output applies to reports")
    try:
        if args.templates is not None:
            rendered = _copy_templates(args.templates)
        elif args.profile:
            rendered = json.dumps(load_profile(), ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        else:
            report = assess(args.manifest)
            rendered = (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
                        if args.format == "json" else _format_report(report))
        if args.output is not None:
            with args.output.open("x", encoding="utf-8", newline="\n") as output:
                output.write(rendered)
        else:
            sys.stdout.write(rendered)
    except (OSError, ValueError, RecursionError) as error:
        print(f"readiness: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
