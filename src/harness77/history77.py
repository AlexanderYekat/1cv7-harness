"""Compare repeat runs on the same inputs and summarize measured stand contention."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
from pathlib import Path, PurePosixPath
import re
import sys

from .report77 import BLOCKED, FAILED, PASSED, SKIPPED, atomic_json, exit_code, sha256_bytes


VERDICTS = (PASSED, FAILED, BLOCKED)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CAUSE = re.compile(r"^[a-z][a-z0-9_]*(?=:|$)")


def mapping(value):
    return value if isinstance(value, dict) else {}


def seconds(value):
    return value if type(value) in (int, float) and 0 <= value < math.inf else None


def hash_value(value):
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def read_report(path, operation=None, *, evidence=None):
    """Read once, checking the recorded link before trusting the child."""
    raw = Path(path).read_bytes()
    if evidence is not None and (evidence.get("complete") is not True or evidence.get("exists") is not True
                                 or evidence.get("size_bytes") != len(raw)
                                 or evidence.get("sha256") != sha256_bytes(raw)):
        raise ValueError("linked report differs from the suite evidence")
    report = mapping(json.loads(raw))
    kind = report.get("operation")
    if (type(report.get("schema_version")) is not int or report["schema_version"] != 1
            or report.get("tool") != "harness77" or kind not in ("run", "suite")
            or (operation is not None and kind != operation)):
        raise ValueError("expected a harness77 run.json or suite.json (schema_version=1)")
    key = "stages" if kind == "run" else "scenarios"
    identifier = report.get(f"{kind}_id")
    rows = report.get(key)
    if (report.get("status") not in VERDICTS or report.get("exit_code") != exit_code(report["status"])
            or not isinstance(identifier, str) or not identifier or not isinstance(rows, list) or not rows):
        raise ValueError("report has an invalid identifier, status, or result list")
    name_key = "stage" if kind == "run" else "id"
    names = set()
    for row in rows:
        name = mapping(row).get(name_key)
        if not isinstance(name, str) or not name or name in names or row.get("status") not in (*VERDICTS, SKIPPED):
            raise ValueError(f"invalid or duplicate result in {key}")
        names.add(name)
    if kind == "suite" and (type(report.get("complete")) is not bool or not isinstance(report.get("name"), str)):
        raise ValueError("suite has no valid name or completion marker")
    return report


def linked_run(suite_path, row):
    evidence = mapping(row.get("report"))
    if not evidence:
        return None, None
    run_id, source = row.get("run_id"), evidence.get("path")
    if (not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", run_id)
            or not isinstance(source, str)):
        raise ValueError("invalid run report link")
    relative = PurePosixPath(source.replace("\\", "/"))
    # The original suite kept runs in its own directory. Current suites share
    # a sibling 'runs' directory to keep the native launcher path short.
    if relative.parts not in (("runs", run_id, "run.json"), ("..", "runs", run_id, "run.json")):
        raise ValueError("run report link escapes the known suite layouts")
    parent = suite_path.parent if relative.parts[0] == "runs" else suite_path.parent.parent
    path = suite_path.parent.joinpath(*relative.parts).resolve()
    if path != parent / "runs" / run_id / "run.json":
        raise ValueError("run report link must resolve inside the suite's runs directory")
    report = read_report(path, "run", evidence=evidence)
    if report["run_id"] != run_id or (row["status"] != BLOCKED and report["status"] != row["status"]):
        raise ValueError("run report identity or outcome differs from the suite scenario")
    expected_project = mapping(row.get("project"))
    actual_project = mapping(mapping(report.get("inputs")).get("profile"))
    if expected_project and actual_project and expected_project != actual_project:
        raise ValueError("run project differs from the suite scenario")
    return path, report


def _attempt(run_path=None, run=None, *, suite_path=None, suite=None, row=None):
    own = row if row is not None else run
    name = row["id"] if row is not None else mapping(run.get("inputs")).get("project_id")
    return {
        "scenario": name if isinstance(name, str) else None,
        "suite": suite.get("name") if suite is not None else None,
        "suite_id": suite.get("suite_id") if suite is not None else None,
        "suite_report": str(suite_path) if suite_path is not None else None,
        "run_id": own.get("run_id"),
        "run_report": str(run_path) if run_path is not None else None,
        "status": own["status"],
        "reason": own.get("reason"),
        "started_at": (run or suite).get("started_at"),
        "duration_s": seconds(run.get("duration_s")) if run is not None else None,
        "suite_scenario_duration_s": seconds(row.get("duration_s")) if row is not None else None,
    }


def _collect(paths):
    selected, issues, attempts, linked = set(), [], [], set()
    for raw in paths:
        path = Path(raw).resolve()
        if path.is_dir():
            selected.update(p.resolve() for p in path.rglob("*.json")
                            if p.name in ("run.json", "suite.json") and not p.is_symlink())
        else:
            selected.add(path)
    runs = {}
    for path in sorted(selected):
        try:
            report = read_report(path)
        except (OSError, ValueError) as error:
            issues.append({"report": str(path), "reason": str(error)})
            continue
        if report["operation"] == "run":
            runs[path] = report
            continue
        for row in report["scenarios"]:
            if row["status"] == SKIPPED:
                continue
            try:
                run_path, run = linked_run(path, row)
            except (OSError, ValueError) as error:
                issues.append({"report": str(path), "scenario": row["id"], "reason": str(error)})
                run_path = run = None
            if run_path is not None:
                linked.add(run_path)
            ref = _attempt(run_path, run, suite_path=path, suite=report, row=row)
            # A live checkpoint's running row is not an observed blocked outcome.
            if (row["status"] == BLOCKED and not report["complete"]
                    and row.get("reason") == "scenario is running; no complete result yet"):
                ref["status"] = "pending"
            attempts.append((ref, run, report))
    run_ids = {ref["run_id"] for ref, run, _ in attempts if run is not None}
    for path, run in runs.items():
        if path not in linked and run["run_id"] not in run_ids:
            attempts.append((_attempt(path, run), run, None))
            run_ids.add(run["run_id"])
    return attempts, issues


def _comparison(ref, run, suite):
    if run is None:
        return None, "linked run evidence unavailable"
    identity = mapping(run.get("comparison"))
    project = hash_value(identity.get("project_sha256"))
    stand = hash_value(identity.get("stand_sha256"))
    if identity.get("schema_version") != 1 or project is None or stand is None:
        return None, "project or stand content fingerprint unavailable"
    if run.get("cancelled") is True or (suite is not None and ref["status"] != run["status"]):
        return None, "outcome was cancelled or changed by suite"
    deadline_block = mapping(run.get("deadlines"))
    limits = {key: seconds(deadline_block.get(key)) for key in (
        "open_timeout_s", "calculation_timeout_s", "cancel_timeout_s", "shutdown_timeout_s",
        "total_timeout_s", "reindex_timeout_s")}
    if (any(value is None for value in limits.values()) or type(identity.get("wait_for_copy")) is not bool
            or not isinstance(run.get("version"), str) or _timestamp(ref) is None):
        return None, "effective runtime settings or start time unavailable"
    suite_path = mapping(mapping(suite.get("inputs")).get("suite")) if suite is not None else {}
    if suite is not None and not hash_value(suite_path.get("sha256")):
        return None, "suite manifest identity unavailable"
    return {"project_sha256": project, "stand_sha256": stand, "suite_manifest_path": suite_path or None,
            "scenario": ref["scenario"], "version": run["version"], "deadlines": limits,
            "wait_for_copy": identity["wait_for_copy"]}, None


def _timestamp(ref):
    try:
        when = datetime.fromisoformat(ref.get("started_at"))
        return when.astimezone(timezone.utc) if when.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _comparisons(attempts, min_slowdown_s, min_slowdown_percent):
    groups = defaultdict(list)
    unmatched = []
    for ref, run, suite in attempts:
        key, reason = _comparison(ref, run, suite)
        if key is None:
            unmatched.append({"attempt": ref, "reason": reason})
        else:
            groups[json.dumps(key, sort_keys=True, ensure_ascii=False)].append(ref)
    comparable, changes, slowdowns = [], [], []
    for key, refs in sorted(groups.items()):
        # Distinct copies of one report are not repeat measurements.
        unique = {ref["run_id"]: ref for ref in reversed(refs)}
        refs = sorted(unique.values(), key=lambda ref: (_timestamp(ref), ref["run_id"]))
        if len(refs) < 2:
            unmatched.append({"attempt": refs[0], "reason": "no other attempt has the same inputs and stand"})
            continue
        identity = json.loads(key)
        comparable.append({"identity": identity, "attempts": refs})
        last_status = {}
        for before, after in zip(refs, refs[1:]):
            if before["status"] != after["status"]:
                changes.append({"before": before, "after": after})
        for after in refs:
            if after["status"] not in (PASSED, FAILED) or after["duration_s"] is None:
                continue
            before = last_status.get(after["status"])
            last_status[after["status"]] = after
            if before is None:
                continue
            delta = round(after["duration_s"] - before["duration_s"], 3)
            percent = 100 * delta / before["duration_s"] if before["duration_s"] else None
            if delta > 0 and delta >= min_slowdown_s and (percent is None or percent >= min_slowdown_percent):
                slowdowns.append({"before": before, "after": after, "increase_s": delta,
                                  "increase_percent": round(percent, 1) if percent is not None else None})
    return comparable, changes, slowdowns, unmatched


def _waits(ref, run):
    platform = next((row for row in run["stages"] if row["stage"] == "platform_check"), {})
    comparison = mapping(run.get("comparison"))
    identity = mapping(comparison.get("stand")) or mapping(run.get("platform"))
    host = hash_value(comparison.get("host_sha256"))
    copy = mapping(platform.get("base_copy"))
    queue = mapping(copy.get("wait"))
    busy = mapping(platform.get("copy_busy"))
    copy_tag = mapping(queue.get("target")) or busy or mapping(copy.get("path")) or mapping(identity.get("copy"))
    copy_resource = {"kind": "base_copy", "target": copy_tag or None, "host_sha256": host}
    mutex_resource = {"kind": "native_registration", "target": None, "host_sha256": host}
    for queue, resource in ((queue, copy_resource),
                            (mapping(mapping(platform.get("open")).get("registration_wait")), mutex_resource)):
        if not queue or queue.get("contended") is False:
            continue
        elapsed = seconds(queue.get("elapsed_s"))
        measured = seconds(queue.get("contention_elapsed_s")) if queue.get("contended") is True else None
        # The old copy protocol emits a positive acquisition duration on success
        # only after CopyPathBusy. Old COM elapsed time includes uncontended work.
        if resource["kind"] == "base_copy" and queue.get("acquired") is True and "contended" not in queue:
            measured = elapsed if elapsed and elapsed > 0 else None
        yield resource, {"attempt": ref, "acquired": queue.get("acquired"), "wait_s": measured,
                         "acquisition_elapsed_s": elapsed, "evidence": (
                             "platform_check.base_copy.wait" if resource["kind"] == "base_copy"
                             else "platform_check.open.registration_wait")}
    if busy or "CopyPathBusy:" in str(platform.get("reason") or ""):
        yield copy_resource, {"attempt": ref, "acquired": False, "wait_s": None, "acquisition_elapsed_s": None,
                              "evidence": "platform_check.reason"}


def _cause(reason, wait=None):
    if not isinstance(reason, str) or not reason:
        return "unknown_reason"
    if "CopyPathBusy:" in reason:
        return "copy_busy"
    code = _CAUSE.match(reason)
    if wait and code and code.group() in ("open_timeout", "total_timeout", "cancelled"):
        return f"{wait}_{code.group()}"
    return code.group() if code else reason


def _blocked(ref, run, wait=None):
    reasons = {}
    if run is not None:
        for row in run["stages"]:
            if row.get("required") and row["status"] == BLOCKED:
                reason = row.get("reason")
                reasons[_cause(reason, wait if row["stage"] == "platform_check" else None)] = {
                    "stage": row["stage"], "reason": reason}
    if not reasons or (run is not None and ref["reason"] != run.get("reason")):
        reason = ref["reason"]
        reasons.setdefault(_cause(reason, wait), {"stage": None, "reason": reason})
    for code, detail in reasons.items():
        yield code, {"attempt": ref, **detail}


def _resources(attempts):
    queue_groups, blocked = {}, defaultdict(list)
    recorded_runs = set()
    for ref, run, _ in attempts:
        wait = None
        if run is not None and ref["run_id"] not in recorded_runs:
            recorded_runs.add(ref["run_id"])
            for resource, detail in _waits(ref, run):
                target = hash_value(mapping(resource["target"]).get("sha256"))
                key = (resource["kind"], resource["host_sha256"], target)
                # Legacy copies can use the same recorded path tag within the archive.
                # With neither a target nor a host, there is no group identity.
                if (resource["kind"] == "base_copy" and target is None
                        or resource["kind"] == "native_registration" and resource["host_sha256"] is None):
                    key += (ref["run_id"],)
                group = queue_groups.setdefault(key, {**resource, "attempts": []})
                group["attempts"].append(detail)
                if detail["acquired"] is False and detail["wait_s"] is not None:
                    wait = "copy_wait" if resource["kind"] == "base_copy" else "registration_wait"
        if ref["status"] == BLOCKED:
            for code, detail in _blocked(ref, run, wait):
                blocked[code].append(detail)
    summary = []
    for resource in queue_groups.values():
        known = [row["wait_s"] for row in resource["attempts"] if row["wait_s"] is not None]
        summary.append({**resource, "measured_attempts": len(known),
                        "unmeasured_attempts": len(resource["attempts"]) - len(known),
                        "total_wait_s": round(sum(known), 3) if known else None})
    return summary, [{"reason_code": key, "count": len(rows), "attempts": rows}
                     for key, rows in sorted(blocked.items(), key=lambda item: (-len(item[1]), item[0]))]


def analyze(paths, *, min_slowdown_s=1.0, min_slowdown_percent=10.0):
    if seconds(min_slowdown_s) is None or seconds(min_slowdown_percent) is None:
        raise ValueError("slowdown thresholds must be finite nonnegative numbers")
    attempts, issues = _collect(paths)
    if not attempts and not issues:
        raise ValueError("no run.json or suite.json found in the supplied paths")
    groups, changes, slowdowns, unmatched = _comparisons(attempts, min_slowdown_s, min_slowdown_percent)
    waits, blocked = _resources(attempts)
    return {"schema_version": 1, "tool": "harness77", "operation": "history",
            "attempts": len(attempts), "comparable_groups": groups, "outcome_changes": changes,
            "slowdowns": slowdowns, "uncompared": unmatched, "blocked": blocked, "stand_wait": waits,
            "issues": issues, "thresholds": {"min_slowdown_s": min_slowdown_s,
                                            "min_slowdown_percent": min_slowdown_percent}}


def emit(report, output):
    if output is not None:
        output = output.resolve()
        if output.name.casefold() in ("run.json", "suite.json"):
            raise ValueError("output must have a name distinct from its source reports")
        atomic_json(output, report)
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


def report_error(operation, error):
    print(json.dumps({"schema_version": 1, "tool": "harness77", "operation": operation,
                      "status": BLOCKED, "exit_code": 2, "reason": str(error)}, ensure_ascii=False), file=sys.stderr)
    return 2


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 history", description=__doc__, allow_abbrev=False)
    parser.add_argument("paths", type=Path, nargs="+", help="report files or roots with run.json and suite.json")
    parser.add_argument("--min-slowdown-s", type=float, default=1.0)
    parser.add_argument("--min-slowdown-percent", type=float, default=10.0)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        report = analyze(args.paths, min_slowdown_s=args.min_slowdown_s,
                         min_slowdown_percent=args.min_slowdown_percent)
        emit(report, args.output)
        return 0 if report["attempts"] else 2
    except (OSError, ValueError) as error:
        return report_error("history", error)
