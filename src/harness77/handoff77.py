"""Summarize a suite checkpoint for a new session and recheck evidence against its workspace."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__, history_inputs77
from .config77 import load_project, load_stand
from .history77 import emit, hash_value, linked_run, mapping, read_report, report_error
from .report77 import BLOCKED, FAILED, PASSED, sha256_file
from .suite77 import load_suite


def _workspace_file(root, name):
    if root is None or not isinstance(name, str):
        return None
    relative = Path(name)
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
        return None
    path = (root / relative).resolve()
    return path if path.is_relative_to(root) else None


def _revision_status(start, finish, current, complete):
    if not start or not current:
        return "unknown"
    if current["commit"] != start.get("commit"):
        return "different_commit"
    if complete and not finish:
        return "unknown"
    if finish and finish.get("commit") != start.get("commit"):
        return "changed_during_suite"
    if start.get("dirty") is not False or current.get("dirty") is not False or (
            finish and finish.get("dirty") is not False):
        return "dirty_worktree"
    return "same_clean_commit"


def _current(suite_report, workspace, suite_path, stand_path):
    recorded = mapping(suite_report.get("revision"))
    finished = mapping(suite_report.get("finished_revision"))
    root = history_inputs77.git_root(workspace)
    current = history_inputs77.revision(root, root=root) if root is not None else None
    recorded_status = _revision_status(recorded, finished, current, suite_report["complete"])
    suite_path = Path(suite_path) if suite_path is not None else _workspace_file(root, recorded.get("suite"))
    stand_path = Path(stand_path) if stand_path is not None else _workspace_file(root, recorded.get("stand"))
    workspace_info = {"revision": current, "revision_status": recorded_status,
                      "suite_profile": str(suite_path.resolve()) if suite_path is not None else None,
                      "stand_profile": str(stand_path.resolve()) if stand_path is not None else None,
                      "suite_manifest_matches": None, "errors": []}
    projects, stand = {}, None
    if suite_path is not None:
        try:
            profile = load_suite(suite_path)
            projects = {item.scenario_id: item.project for item in profile.scenarios}
            manifest = hash_value(mapping(suite_report.get("inputs")).get("sha256"))
            if manifest is not None:
                workspace_info["suite_manifest_matches"] = sha256_file(profile.path) == manifest
        except (OSError, ValueError, RuntimeError) as error:
            workspace_info["errors"].append({"input": "suite", "reason": str(error)})
    if stand_path is not None:
        try:
            stand = history_inputs77.stand_digest(load_stand(stand_path))
        except (OSError, ValueError, RuntimeError) as error:
            workspace_info["errors"].append({"input": "stand", "reason": str(error)})
    return workspace_info, projects, stand


def _relevance(run, project, stand, workspace):
    if run is None:
        return {"status": "report_unverified", "project_matches": None, "stand_matches": None}
    facts = mapping(run.get("comparison"))
    original_project, original_stand = (hash_value(facts.get(key)) for key in ("project_sha256", "stand_sha256"))
    same_stand = original_stand == stand if original_stand is not None and stand is not None else None
    same_project, error = None, None
    if original_project is not None and project is not None:
        try:
            same_project = history_inputs77.project_digest(load_project(project)) == original_project
        except (OSError, ValueError, RuntimeError) as caught:
            error = str(caught)
    same_version = run["version"] == __version__ if isinstance(run.get("version"), str) else None
    if False in (same_project, same_stand, same_version):
        status = "inputs_changed"
    elif (same_project, same_stand, same_version) == (True, True, True):
        status = "current" if (workspace["revision_status"] == "same_clean_commit"
                              and workspace["suite_manifest_matches"] is True) else "inputs_match"
    else:
        status = "unknown"
    result = {"status": status, "project_matches": same_project, "stand_matches": same_stand,
              "harness_version_matches": same_version}
    if error is not None:
        result["error"] = error
    return result


def _step(stage, scenario, path):
    return {"scenario": scenario, "stage": stage["stage"], "status": stage["status"],
            "reason": stage.get("reason"), "report": str(path)}


def _first_problem(run, row, path, suite_path):
    if run is not None:
        for stage in run["stages"]:
            if stage.get("required") and stage["status"] in (FAILED, BLOCKED):
                result = _step(stage, row["id"], path)
                result["diagnostics"] = [{key: d[key] for key in ("code", "path", "line", "column", "message")
                                          if key in d} for d in stage.get("diagnostics", [])[:3]
                                         if isinstance(d, dict)]
                result["tests"] = [{key: str(test[key])[:200] for key in
                                    ("name", "status", "expect", "command", "expect_value", "value")
                                    if key in test} for test in stage.get("tests", [])
                                   if isinstance(test, dict) and test.get("expectation_met") is False][:3]
                return result
    return {"scenario": row["id"], "stage": None, "status": row["status"],
            "reason": row.get("reason"), "report": str(suite_path)}


def _next_check(row, problem, run, error):
    if error or (run is None and row.get("run_id")):
        return "retrieve the linked run report or repeat the scenario"
    if run is not None and row["status"] == BLOCKED and row.get("reason") != run.get("reason"):
        return "resolve the suite stop reason before repeating this scenario"
    if problem["stage"] is None:
        return "resolve the recorded reason and run this scenario"
    return "repeat the recorded stage and run the remaining tests"


def summarize(suite_path, *, workspace=None, current_suite=None, current_stand=None):
    suite_path = Path(suite_path).resolve()
    suite = read_report(suite_path, "suite")
    workspace = Path(workspace).resolve() if workspace is not None else Path.cwd()
    context, projects, stand = _current(suite, workspace, current_suite, current_stand)
    last_checked, last_passed = None, None
    remaining, scenarios = [], []
    for row in suite["scenarios"]:
        issue = None
        try:
            path, run = linked_run(suite_path, row)
        except (OSError, ValueError) as error:
            path = run = None
            issue = str(error)
        relevance = _relevance(run, projects.get(row["id"]), stand, context)
        item = {"id": row["id"], "status": row["status"], "run_id": row.get("run_id"),
                "run_report": str(path) if path is not None else None,
                "platform_checked": run.get("platform_checked") is True if run is not None else None,
                "evidence": relevance}
        if issue is not None:
            item["link_issue"] = issue
            item["expected_relative_report"] = mapping(row.get("report")).get("path")
        scenarios.append(item)
        if run is not None:
            for stage in run["stages"]:
                if stage.get("required") and stage["status"] in (PASSED, FAILED):
                    last_checked = {**_step(stage, row["id"], path), "evidence": relevance["status"]}
                    if stage["status"] == PASSED:
                        last_passed = last_checked
        if row["status"] != PASSED or run is None or relevance["status"] == "inputs_changed":
            problem = _first_problem(run, row, path, suite_path)
            rerun = _next_check(row, problem, run, issue)
            if row["status"] == PASSED and relevance["status"] == "inputs_changed":
                rerun = "repeat this scenario with the current inputs"
            remaining.append({"problem": problem, "next_check": rerun, "evidence": relevance["status"],
                              "suite_stop": row.get("reason") if row["status"] == BLOCKED and run is not None
                              and row.get("reason") != run.get("reason") else None})
    junit = suite_path.parent / "junit.xml"
    junit_record = mapping(suite.get("junit"))
    try:
        junit_link = (str(junit) if junit_record.get("complete") is True and not junit.is_symlink()
                      and sha256_file(junit) == junit_record.get("sha256") else None)
    except OSError:
        junit_link = None
    from . import project_rules77
    rules = {}
    if (workspace / project_rules77.FILE).is_file():
        rules["project_rules"] = project_rules77.inspect(workspace)
    return {"schema_version": 1, "tool": "harness77", "operation": "handoff", **rules,
            "suite": {"id": suite["suite_id"], "name": suite["name"], "status": suite["status"],
                      "reason": suite.get("reason"), "complete": suite["complete"],
                      "cancelled": suite.get("cancelled"), "report": str(suite_path), "junit": junit_link},
            "revision": suite.get("revision"), "finished_revision": suite.get("finished_revision"), "workspace": context,
            "last_checked_step": last_checked, "last_passed_step": last_passed, "remaining": remaining,
            "scenarios": scenarios}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 handoff", description=__doc__, allow_abbrev=False)
    parser.add_argument("suite_report", type=Path)
    parser.add_argument("--workspace", type=Path, help="current Git working tree (default: working directory)")
    parser.add_argument("--suite", type=Path, help="current suite profile; auto-detected from Git when recorded")
    parser.add_argument("--stand", type=Path, help="current stand profile; auto-detected from Git when recorded")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        report = summarize(args.suite_report, workspace=args.workspace, current_suite=args.suite,
                           current_stand=args.stand)
        if args.output is not None and args.output.resolve() == args.suite_report.resolve():
            raise ValueError("output must be distinct from the suite report")
        emit(report, args.output)
        return 0
    except (OSError, ValueError) as error:
        return report_error("handoff", error)
