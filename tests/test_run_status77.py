"""Task 127. Only portable simulation and synthetic records, never a native run."""

from contextlib import ExitStack
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from harness77 import (__version__, artifacts, basecopy77, config77, history_inputs77, mcp77, project_status77,
                       run77, run_status77, suite77, visual77)
from harness77.deadlines77 import ManualClock
from harness77.report77 import Stage, atomic_json, file_evidence, sha256_bytes
from stage4_fixtures import base_scenario, run, write_project, write_sim_stand
from test_run77_configuration import GLOBAL, LOG_LINE, fake_base


SECRET = "CANARY_127"
ID = "проверка-127.v2"
TITLES = r"Software\1C\1Cv7\7.7\Titles"
MCP_TIMEOUT_S = 120  # Includes starting a fresh Python process, as in test_mcp77.


def legacy_report(report):
    """Drop the fields introduced together by run-status, keeping older evidence."""
    del report["input_version"]
    stages = {row["stage"]: row for row in report["stages"]}
    platform = stages["platform_check"]
    for key in ("run_id", "ert_sha256", "simulation_phase_ends_s"):
        platform.pop(key, None)
    platform.get("base_copy", {}).get("session_log", {}).pop("file", None)
    for item in stages.get("configuration", {}).get("evidence", []):
        item.pop("changes_sha256", None)
    report.get("configuration", {}).pop("changes_sha256", None)
    stages["static"].pop("source_paths_sha256", None)
    stages.get("visual", {}).pop("inputs_sha256", None)
    for row in stages["tests"].get("tests", []):
        row.pop("operation_name", None)


def project_at(root, scenario=None):
    project = write_project(root, project_id=SECRET)
    stand = write_sim_stand(root, scenario or base_scenario(), name=SECRET, base="excluded-base")
    home = root / ".harness77"
    home.mkdir()
    config = home / "config.json"
    atomic_json(config, {"schema_version": 1, "version": __version__, "sha256": "a" * 64,
                         "bindings": {"project": "../project.toml", "stand": "../stand.toml"}})
    (root / "harness77.txt").write_text(SECRET, encoding="utf-8")
    return project, stand, config


def files(root):
    def content(path):
        # Windows denies reads of the final locked byte while the writer lives.
        if path.name == "run.owner":
            with path.open("rb", buffering=0) as stream:
                return stream.read(32), path.stat().st_size
        return path.read_bytes()

    return {path.relative_to(root): (path.stat().st_mtime_ns, content(path) if path.is_file() else None)
            for path in root.rglob("*")}


def request(i, method, **params):
    return json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)).encode() + b"\n"


class RunStatusTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / SECRET
        self.project, self.stand, self.config = project_at(self.root)
        self.runs = self.root / ".artifacts" / "runs"
        self.folder = self.runs / ID
        self.final = self.folder / "run.json"
        self.start()

    def start(self, activation=None):
        self.output, self.log = io.BytesIO(), io.StringIO()
        with patch.dict(os.environ, HARNESS77_LOCAL_CONFIG=str(activation or "")):
            self.server = mcp77.Server(io.BytesIO(), self.output, cwd=self.root, log=self.log)
        self.number = 0
        init = self.rpc("initialize", protocolVersion="2025-06-18")
        self.assertIn("run-status", init["instructions"])
        self.server._handle(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
        tool, = [t for t in self.rpc("tools/list")["tools"] if t["name"] == "run-status"]
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertEqual(tool["inputSchema"]["required"], ["run_id"])
        self.assertFalse(tool["inputSchema"]["additionalProperties"])
        self.schema = tool["outputSchema"]

    def rpc(self, method, **params):
        self.number += 1
        offset = self.output.tell()
        self.server._handle(request(self.number, method, **params))
        for worker in self.server.workers:
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
        reply = json.loads(self.output.getvalue()[offset:])
        self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", self.number))
        return reply["result"]

    def schema_check(self, data, schema):
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(set(data), set(schema["required"]))
        for key, value in data.items():
            spec = schema["properties"][key]
            if spec.get("type") == "object":
                self.schema_check(value, spec)
            if "enum" in spec:
                self.assertIn(value, spec["enum"])

    def status(self, run_id=ID, *, code=None):
        result = self.rpc("tools/call", name="run-status", arguments={"run_id": run_id},
                          _meta={"progressToken": SECRET})
        data = result["structuredContent"]
        self.assertEqual(data, run_status77.read_status(self.root, run_id, activation=self.server.activation))
        self.assertEqual(result["isError"], code is not None, data)
        self.assertEqual(data["code"], code)
        self.assertEqual(data, json.loads(result["content"][0]["text"]))
        self.assertEqual(len(result["content"]), 1)
        self.schema_check(data, self.schema)
        self.assertFalse(data["launch_performed"])
        if code:
            self.assertIsNone(data["result"])
            self.assertIsNone(data["run_id"])
        for forbidden in (SECRET, str(self.root.parent), "argv", "cwd", "stdout", "stderr", "module.1s", "form.ert"):
            self.assertNotIn(forbidden, json.dumps(result, ensure_ascii=False) + self.log.getvalue())
        return data

    def execute(self, scenario=None, run_id=ID, **kwargs):
        if scenario:
            write_sim_stand(self.root, scenario, name=SECRET, base="excluded-base")
        return run(self.project, self.stand, self.runs, run_id=run_id, **kwargs)

    def test_completed_and_legacy(self):
        report = self.execute()
        self.start()
        data = self.status()
        self.assertEqual((data["status"], data["result"], data["tests"], data["exit_code"]),
                         ("completed", "passed", "passed", 0))
        self.assertEqual(data["stage"], "report")
        self.assertFalse(data["platform_checked"])
        self.assertFalse(data["one_c_started"])
        self.assertEqual(data["cleanup"]["status"], "not_applicable")
        self.assertEqual(data["freshness"], "inputs_match")
        version = data["input_version"]
        self.assertEqual(version["harness77_version"], __version__)
        for key in ("project_sha256", "stand_sha256"):
            self.assertEqual(version[key], report["comparison"][key])
        report.pop("comparison")
        legacy_report(report)
        atomic_json(self.final, report)
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "unknown"))
        self.assertIsNone(data["input_version"]["stand_sha256"])
        (self.root / "module.1s").write_bytes(b"different")
        self.assertEqual(self.status()["freshness"], "stale")

    def test_expected_failure_and_same_size_input_replacement(self):
        write_project(self.root, project_id=SECRET, tests=(("control-42", "failed"),))
        scenario = base_scenario(operations=[{"name": "control-42", "status": "failed", "value": SECRET}])
        self.execute(scenario)
        original = self.status()
        self.assertEqual((original["result"], original["tests"], original["freshness"]),
                         ("passed", "passed", "inputs_match"))
        for name in ("module.1s", "form.ert"):
            path = self.root / name
            info, raw = path.stat(), path.read_bytes()
            path.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            current = self.status()
            self.assertEqual(current["input_version"], original["input_version"])
            self.assertEqual((current["result"], current["freshness"]), ("passed", "stale"))
            path.write_bytes(raw)

    def test_resume_project_digest_binds_test_expectations(self):
        report = self.execute(base_scenario(operations=[dict(name="control-42", status="failed", value=SECRET)]))
        digest = history_inputs77.project_digest(config77.load_project(self.project))
        self.assertEqual(report["comparison"]["project_sha256"], digest)
        self.assertEqual(report["version"], __version__)
        self.start()
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            atomic_json(self.final, report)
            original = self.status()
            self.assertEqual((original["result"], original["tests"], original["exit_code"]), ("failed", "failed", 1))
            self.assertEqual(original["freshness"], "unknown" if legacy else "inputs_match")
            # Rejudge the same operation by changing only run.json. Both copies
            # of the expectation and every summary agree, but the profile does not.
            altered = deepcopy(report)
            altered["inputs"]["tests"][0]["expect"] = "failed"
            stage = altered["stages"][-1]
            stage["tests"][0].update(expect="failed", expectation_met=True)
            stage.update(status="passed", reason=None)
            altered.update(status="passed", exit_code=0, reason=None)
            atomic_json(self.final, altered)
            with self.subTest(legacy=legacy):
                self.status(code="invalid_report")

    def check_inline_expectation(self, *, native):
        scenario = base_scenario(operations=[dict(name="control-42", status="failed", value=SECRET)])
        if native:
            report, _, _ = self.native_records(scenario)
        else:
            report = self.execute(scenario)
        self.start()
        source = self.root / "module.1s"
        original = source.read_bytes()
        for changed, comparison in ((True, True), (False, False), (True, False)):
            source.write_bytes(original + b" " if changed else original)
            saved = deepcopy(report)
            if not comparison:
                del saved["comparison"]
            with self.subTest(changed=changed, comparison=comparison):
                atomic_json(self.final, saved)
                data = self.status()
                self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("failed", "failed", 1))
                self.assertEqual(data["freshness"], "stale" if changed else "unknown")
                self.assertEqual(data["input_version"]["profile_sha256"], sha256_bytes(self.project.read_bytes()))
                saved["inputs"]["tests"][0]["expect"] = "failed"
                stage = saved["stages"][-1]
                stage["tests"][0].update(expect="failed", expectation_met=True)
                stage.update(status="passed", reason=None)
                saved.update(status="passed", exit_code=0, reason=None)
                atomic_json(self.final, saved)
                self.status(code="invalid_report")

    def test_resume_inline_expectation_simulation(self):
        self.check_inline_expectation(native=False)

    def test_resume_inline_expectation_protocol(self):
        self.check_inline_expectation(native=True)

    def check_test_row(self, *, native):
        report = self.native_records()[0] if native else self.execute()
        self.start()
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            atomic_json(self.final, report)
            self.assertEqual(self.status()["result"], "passed")
            row = report["stages"][-1]["tests"][0]
            for extra in (dict(expect_value=SECRET), dict(expect_json="41"), dict(json_labels={}),
                          dict(expect_json_file=SECRET), dict(operation_status="failed"),
                          dict(operation_status="passed"), dict(structured={})):
                with self.subTest(legacy=legacy, field=extra):
                    with patch.dict(row, extra):
                        atomic_json(self.final, report)
                    self.status(code="invalid_report")

    def test_resume_test_row_simulation(self):
        self.check_test_row(native=False)

    def test_resume_test_row_protocol(self):
        self.check_test_row(native=True)

    def test_resume_test_row_cannot_drop_unmet_value_from_declaration(self):
        write_project(self.root, project_id=SECRET, tests=[dict(name="control-42", expect="passed",
                                                               expect_value=SECRET)])
        report = self.execute()
        (self.root / "module.1s").write_bytes(b"// changed")
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            atomic_json(self.final, report)
            self.assertEqual(self.status()["tests"], "failed")
            saved = deepcopy(report)
            del saved["inputs"]["tests"][0]["expect_value"]
            stage = saved["stages"][-1]
            stage["tests"][0].update(value_met=True, expectation_met=True)
            stage.update(status="passed", reason=None)
            saved.update(status="passed", exit_code=0, reason=None)
            atomic_json(self.final, saved)
            with self.subTest(legacy=legacy):
                self.status(code="invalid_report")

    def test_resume_changed_expectation_preserves_historical_result(self):
        write_project(self.root, project_id=SECRET, tests=(("control-42", "failed"),))
        report = self.execute(base_scenario(operations=[dict(name="control-42", status="failed")]))
        write_project(self.root, project_id=SECRET)
        legacy = deepcopy(report)
        legacy_report(legacy)
        no_digest = {k: v for k, v in legacy.items() if k != "comparison"}
        current_digest = history_inputs77.project_digest(config77.load_project(self.project))
        other_version = dict(legacy, version="0.0.0",
                             comparison=dict(legacy["comparison"], project_sha256=current_digest))
        for variant, saved in (("new", report), ("legacy", legacy), ("no comparison", no_digest),
                               ("different version", other_version)):
            with self.subTest(variant=variant):
                atomic_json(self.final, saved)
                data = self.status()
                self.assertEqual((data["result"], data["tests"], data["freshness"]), ("passed", "passed", "stale"))

    def test_failures_cancellation_timeout(self):
        failed = base_scenario(operations=[{"name": "control-42", "status": "failed", "value": SECRET}])
        for name, scenario, result, tests, cancelled, timeout in (
            ("failed", failed, "failed", "failed", False, None),
            ("compile", base_scenario(load={"status": "failed"}), "failed", "skipped", False, None),
            ("blocked", base_scenario(operations=[]), "blocked", "blocked", False, None),
            ("cancel", base_scenario(cancel_at_s=1, duration_s=5), "blocked", "skipped", True, None),
            ("timeout", base_scenario(duration_s=120), "blocked", "skipped", False, "calculation"),
        ):
            with self.subTest(name=name):
                self.execute(scenario, run_id=name)
                got = self.status(name)
                self.assertEqual((got["result"], got["tests"], got["cancelled"], got["timeout_phase"]),
                                 (result, tests, cancelled, timeout))
                self.assertEqual(got["timed_out"], bool(timeout))

    def test_simulation_explicit_stop_excludes_success(self):
        report = self.execute()
        for row in (report, report["stages"][-2]):
            for reason in ("cancelled", "open_timeout", "calculation_timeout", "total_timeout",
                           "compilation_failed", "shutdown_error", "artifact_write_error", "database_path_missing"):
                with self.subTest(reason=reason, stage=row.get("stage")):
                    row["reason"] = reason
                    atomic_json(self.final, report)
                    row["reason"] = None
                    self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_simulation_cancellation_and_timeout_cannot_be_denied(self):
        for name, scenario, cause in (("cancel", base_scenario(cancel_at_s=1), "cancelled"),
                                      ("expire", base_scenario(duration_s=75), "calculation_timeout")):
            report = self.execute(scenario, run_id=name)
            platform = report["stages"][-2]
            self.assertEqual(platform["reason"], cause)
            self.assertEqual(self.status(name)["result"], "blocked")
            for row in (report, platform):
                row.update(cancelled=False, timeout_phase=None)
            for case in ("reason", "duration", "observation"):
                if case != "reason":
                    if name != "cancel":
                        break
                    report["reason"] = platform["reason"] = None
                    if case == "observation":
                        del platform["phase_durations_s"]["cancel"]
                with self.subTest(name=name, case=case):
                    atomic_json(self.runs / name / "run.json", report)
                    self.status(name, code="invalid_report")

    def test_resume_stop_phase_matches_simulation_measurements(self):
        self.start()
        # Only the new format proves exact equality. In a legacy report
        # use a definite overrun, outside millisecond rounding uncertainty.
        for run_id, legacy, duration in ((ID, False, 60), ("legacy", True, 60.002)):
            report = self.execute(base_scenario(duration_s=duration), run_id=run_id)
            platform = report["stages"][-2]
            self.assertEqual(platform["simulation_phase_ends_s"], {"open": 1, "calculation": 1 + duration})
            final = self.runs / run_id / "run.json"
            if legacy:
                legacy_report(report)
                atomic_json(final, report)
            self.assertEqual(self.status(run_id)["timeout_phase"], "calculation")
            for phase in ("open", "total", None):
                with self.subTest(legacy=legacy, phase=phase):
                    for row in (report, platform):
                        row.update(timeout_phase=phase, reason=phase and phase + "_timeout")
                    atomic_json(final, report)
                    self.status(run_id, code="invalid_report")

    def test_resume_stop_cancel_in_simulation_journal(self):
        report = self.execute(base_scenario(cancel_at_s=1))
        journal = self.folder / "observations.jsonl"
        cancel, = [line for line in journal.read_bytes().splitlines() if json.loads(line)["phase"] == "cancel"]
        platform = report["stages"][-2]
        del platform["phase_durations_s"]["cancel"]
        report["observations"]["tail"] = [e for e in report["observations"]["tail"] if e["phase"] != "cancel"]
        atomic_json(self.final, report)
        self.start()
        self.assertIs(self.status()["cancelled"], True)
        for row in (report, platform):
            row.update(cancelled=False, reason=None)
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        # A foreign or unfinished row cannot override a legitimate timeout.
        self.execute(base_scenario(duration_s=75), run_id="timeout")
        with (self.runs / "timeout" / "observations.jsonl").open("ab") as stream:
            stream.write(cancel + b"\n" + json.dumps(dict(json.loads(cancel), run_id="timeout")).encode())
        self.assertIs(self.status("timeout")["cancelled"], False)

    def test_resume_stop_simulation_overrun_and_cancel_priority(self):
        for name, opening, calculation, cancel, phase in (
                ("opening", 30, 2, None, "open"), ("overshoot", 1, 500, None, "calculation"),
                ("cancel-first", 1, 500, 60, None), ("rounded", 29.9999, 60.0001, None, "calculation")):
            with self.subTest(name=name):
                scenario = base_scenario(duration_s=calculation, samples=1, cancel_at_s=cancel)
                scenario["open"]["duration_s"] = opening
                report = self.execute(scenario, run_id=name)
                self.assertEqual(report["status"], "blocked")
                data = self.status(name)
                self.assertEqual((data["timeout_phase"], data["cancelled"]), (phase, cancel is not None))
                if name == "overshoot":
                    for row in (report, report["stages"][-2]):
                        row.update(timeout_phase="total", reason="total_timeout")
                    atomic_json(self.runs / name / "run.json", report)
                    self.status(name, code="invalid_report")

    def test_resume_stop_open_budget_includes_rounded_copy_wait(self):
        scenario = base_scenario()
        scenario["open"]["duration_s"] = 29.8997
        write_sim_stand(self.root, scenario, name=SECRET, base="excluded-base")
        self.configuration_profile()
        project, stand = config77.load_project(self.project), config77.load_stand(self.stand)
        deadlines = config77.resolve_deadlines(project, stand, {})
        acquire = basecopy77.acquire
        for name, delay, acquired in (("waiting", 30.1, False), ("acquired", 0.1004, True)):
            with self.subTest(name=name):
                clock, cancel = ManualClock(), threading.Event()

                def busy_once(*args):
                    if clock.now() == 0:
                        raise basecopy77.CopyPathBusy
                    return acquire(*args)

                with (patch.object(basecopy77, "acquire", busy_once),
                      patch.object(run77, "Clock", return_value=clock),
                      patch.object(cancel, "wait", lambda _: clock.advance(delay))):
                    report = run77.execute(project, stand, deadlines, output_root=self.runs, run_id=name,
                                           clock=ManualClock(), wait_for_copy=True, cancel=cancel)
                platform = report["stages"][-2]
                wait = platform["base_copy"]["wait"]
                self.assertEqual((wait["acquired"], wait["elapsed_s"]), (acquired, round(delay, 3)))
                self.assertEqual(self.status(name)["timeout_phase"], "open")
                for row in (report, platform):
                    row.update(timeout_phase="total", reason="total_timeout")
                atomic_json(self.runs / name / "run.json", report)
                self.status(name, code="invalid_report")

    def test_simulation_pass_requires_successful_shutdown(self):
        scenario = base_scenario()
        scenario["shutdown"]["status"] = "failed"
        self.execute(scenario, run_id="shutdown-error")
        self.assertEqual(self.status("shutdown-error")["result"], "blocked")
        report = self.execute(base_scenario())
        for shutdown in (dict(report["shutdown"], status="failed"), None, {}):
            with self.subTest(shutdown=shutdown):
                report["shutdown"] = report["stages"][2]["shutdown"] = shutdown
                atomic_json(self.final, report)
                self.status(code="invalid_report")

    def test_stopped_simulation_cannot_be_relabelled_as_passed(self):
        passed = self.execute(run_id="passed")["stages"][-1]
        for run_id, phase, change in (("cancel", "calculation", {"cancel_at_s": 1}),
                                      ("timeout", "calculation", {"duration_s": 75, "samples": 1}),
                                      ("limit", "calculation", {"duration_s": 60}),
                                      ("open-cancel", "open", {"cancel_at_s": 1}),
                                      ("open-timeout", "open", {"duration_s": 31})):
            scenario = base_scenario()
            scenario[phase].update(change)
            with self.subTest(run_id=run_id):
                report = self.execute(scenario, run_id=run_id)
                self.assertEqual(self.status(run_id)["result"], "blocked")
                platform = report["stages"][-2]
                for row in (report, platform):
                    row.update(status="passed", reason=None, cancelled=False, timeout_phase=None)
                report["exit_code"] = 0
                report["stages"][-1] = passed
                platform["load"] = scenario["calculation"]["load"]
                final = self.runs / run_id / "run.json"
                atomic_json(final, report)
                self.status(run_id, code="invalid_report")
                # The bound scenario alone contradicts success, even after
                # removing the recorded cancellation and elapsed time.
                del report["observations"], platform["phase_durations_s"], platform["simulation_phase_ends_s"]
                atomic_json(final, report)
                self.status(run_id, code="invalid_report")

    def test_resume_bound_simulation_timeout_cannot_be_extended_afterwards(self):
        passed = self.execute(run_id="control")["stages"][-1]
        scenario = base_scenario(duration_s=60)
        report = self.execute(scenario)
        self.assertEqual(self.status()["timeout_phase"], "calculation")
        platform = report["stages"][-2]
        for row in (report, platform):
            row.update(status="passed", reason=None, cancelled=False, timeout_phase=None)
        report["exit_code"] = 0
        report["stages"][-1] = passed
        platform["load"] = scenario["calculation"]["load"]
        deadlines = report["deadlines"]
        self.assertEqual(deadlines["sources"]["calculation"], "project")
        deadlines.update(calculation_timeout_s=61.0, phase_sum_s=121.0)
        atomic_json(self.final, report)
        self.start()
        with self.subTest(source="project"):
            self.status(code="invalid_report")
        # A claimed override cannot supersede the executor's observed limit.
        deadlines["sources"]["calculation"] = "cli"
        atomic_json(self.final, report)
        with self.subTest(source="cli"):
            self.status(code="invalid_report")
        del report["observations"]
        atomic_json(self.final, report)
        with self.subTest(source="observations.jsonl"):
            self.status(code="invalid_report")
        (self.folder / "observations.jsonl").unlink()
        deadlines["sources"]["calculation"] = "project"
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            atomic_json(self.final, report)
            with self.subTest(profile_only=True, legacy=legacy):
                self.status(code="invalid_report")

    def test_resume_bound_simulation_budget_sources_and_samples(self):
        # A real CLI override can extend the project limit.
        report = self.execute(base_scenario(duration_s=60), overrides={"calculation_timeout_s": 61})
        self.assertEqual(self.status()["result"], "passed")
        for key in ("phase_deadline_s", "phase_remaining_s", "total_remaining_s"):
            with self.subTest(key=key):
                bad = deepcopy(report)
                sample = next(e for e in bad["observations"]["tail"] if e["phase"] == "calculation")
                sample[key] -= 1
                atomic_json(self.final, bad)
                self.status(code="invalid_report")
        # The stand supplies the limit only if the project did not declare it.
        text = self.project.read_text(encoding="utf-8").replace("calculation_timeout_s = 60\n", "")
        self.project.write_text(text, encoding="utf-8")
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write("\n[deadlines]\ncalculation_timeout_s=61\n")
        saved = self.execute(run_id="stand")
        self.assertEqual(self.status("stand")["result"], "passed")
        saved["deadlines"].update(calculation_timeout_s=62.0, phase_sum_s=122.0)
        del saved["observations"]
        (self.runs / "stand" / "observations.jsonl").unlink()
        atomic_json(self.runs / "stand" / "run.json", saved)
        self.status("stand", code="invalid_report")

    def test_simulation_timing_evidence_survives_scenario_edit(self):
        report = self.execute()
        (self.root / "scenario.json").write_bytes(b"{}")
        self.assertEqual(self.status()["freshness"], "stale")
        for case in ("cancel", "elapsed", "phase", "expired", "clock", "total"):
            with self.subTest(case=case):
                bad = deepcopy(report)
                durations = bad["stages"][-2]["phase_durations_s"]
                observation = bad["observations"]["tail"][2]
                if case == "cancel":
                    durations["cancel"] = 0.0
                elif case == "elapsed":
                    durations["calculation"] = 75
                elif case == "phase":
                    observation["phase"] = "cancel"
                elif case == "clock":
                    bad["stages"][-2]["simulation_phase_ends_s"]["calculation"] = 61
                elif case == "total":
                    bad["deadlines"]["total_timeout_s"] = 1
                else:
                    observation["phase_remaining_s"] = -15
                atomic_json(self.final, bad)
                self.status(code="invalid_report")

    def test_simulation_deadline_rounding_no_steps_and_shutdown(self):
        for run_id, calculation in (("rounded", {"duration_s": 59.9999}),
                                    ("last-bit", {"duration_s": 60, "samples": 7}),
                                    ("fractional", {"duration_s": 1, "samples": 3, "cancel_at_s": 1}),
                                    ("empty", {"duration_s": 70, "samples": 0, "cancel_at_s": 1})):
            with self.subTest(run_id=run_id):
                scenario = base_scenario(**calculation)
                scenario["shutdown"].update(cancel_at_s=1, duration_s=40)
                report = self.execute(scenario, run_id=run_id)
                self.assertEqual(report["status"], "passed")
                platform = report["stages"][-2]
                ends = platform["simulation_phase_ends_s"]
                self.assertLess(ends["calculation"], ends["open"] + 60)
                if run_id in ("rounded", "last-bit"):
                    self.assertEqual(platform["phase_durations_s"]["calculation"], 60)
                self.assertEqual(self.status(run_id)["result"], "passed")

    def test_matching_blocked_expectation_keeps_the_stage_blocked(self):
        write_project(self.root, project_id=SECRET, tests=(("control-42", "blocked"),))
        scenario = base_scenario(operations=[{"name": "control-42", "status": "blocked"}])
        report = self.execute(scenario)
        self.assertIs(report["stages"][-1]["tests"][0]["expectation_met"], True)
        data = self.status()
        self.assertEqual((data["tests"], data["result"], data["exit_code"]), ("blocked", "blocked", 2))

    def test_resume_simulation_complete_empty_result(self):
        for size in (0, 1, 2):
            run_id = f"csv-{size}"
            payload = b"x" * size
            spec = dict(name="r.csv", size_bytes=size, expected_sha256=sha256_bytes(payload))
            report = self.execute(base_scenario(result_files=[spec]), run_id=run_id)
            folder = self.runs / run_id
            target = folder / "results" / "r.csv"
            self.assertEqual(target.read_bytes(), payload)
            item, = report["result_files"]
            self.assertEqual(item, dict(name="r.csv", path="results/r.csv", exists=True, complete=True,
                                        size_bytes=size, sha256=spec["expected_sha256"], sha256_matches=True))
            self.assertEqual(report["status"], "passed")
            for legacy in (False, True):
                if legacy:
                    legacy_report(report)
                atomic_json(folder / "run.json", report)
                with self.subTest(size=size, legacy=legacy):
                    data = self.status(run_id)
                    self.assertEqual((data["result"], data["tests"]), ("passed", "passed"))
                    self.assertEqual(data["freshness"], "unknown" if legacy else "inputs_match")
                with self.subTest(size=size, legacy=legacy, change="contents"):
                    target.write_bytes(b"y" * (size or 1))
                    self.status(run_id, code="invalid_report")
                    target.write_bytes(payload)
                if size == 0:
                    for change in (dict(sha256="0" * 64), dict(size_bytes=1), dict(exists=False),
                                   dict(complete=False), dict(sha256_matches=False)):
                        with self.subTest(legacy=legacy, change=change):
                            bad = deepcopy(report)
                            bad["result_files"] = bad["stages"][-2]["result_files"] = [dict(item, **change)]
                            atomic_json(folder / "run.json", bad)
                            self.status(run_id, code="invalid_report")

    def test_simulation_requires_all_declared_files_and_their_expected_hashes(self):
        expected = sha256_bytes(b"aaa")
        scenario = base_scenario(result_files=[{"name": "nested/one", "size_bytes": 3, "fill": "a",
                                                "expected_sha256": expected},
                                               {"name": "two", "size_bytes": 3}])
        report = self.execute(scenario)
        self.start()
        self.assertEqual(self.status()["result"], "passed")
        first, second = report["result_files"]
        path = self.folder / first["path"]
        target = self.folder / second["path"]
        for case in ("omitted", "hash", "size", "path", "extra"):
            with self.subTest(case=case):
                path.write_bytes(b"aaa")
                target.write_bytes(b"xxx")
                items = [first, second]
                if case == "omitted":
                    path.unlink()
                    items.pop(0)
                elif case == "hash":
                    path.write_bytes(b"bbb")
                    items[0] = dict(first, sha256=sha256_bytes(b"bbb"))
                elif case == "size":
                    target.write_bytes(b"xxxx")
                    items[1] = file_evidence(target, root=self.folder, complete=True)
                elif case == "path":
                    items[1] = first
                elif case == "extra":
                    items.append(second)
                # Both copies in run.json agree, including when the file is omitted.
                report["result_files"] = report["stages"][2]["result_files"] = items
                atomic_json(self.final, report)
                self.status(code="invalid_report")

    def test_simulation_fill_binds_result_without_explicit_digest(self):
        specs = [{"name": "default", "size_bytes": 3},
                 {"name": "repeat", "size_bytes": 131077, "fill": "aéZ"}]
        report = self.execute(base_scenario(result_files=specs))
        self.start()
        self.assertEqual(self.status()["result"], "passed")
        for index, item in enumerate(report["result_files"]):
            with self.subTest(name=item["name"]):
                path = self.folder / item["path"]
                original = path.read_bytes()
                path.write_bytes(original[:-1] + b"!")
                replacement = file_evidence(path, root=self.folder, complete=True)
                bad = deepcopy(report)
                bad["result_files"][index] = bad["stages"][2]["result_files"][index] = replacement
                atomic_json(self.final, bad)
                try:
                    self.status(code="invalid_report")
                finally:
                    path.write_bytes(original)

    def test_simulation_pass_must_agree_with_bound_scenario(self):
        original = self.execute()
        scenario_path = self.root / "scenario.json"
        for key, value in (("open", {"status": "missing-base"}), ("shutdown", {"status": "failed"}),
                           ("observed_run_id", SECRET), ("observed_ert_sha256", "0" * 64),
                           ("load", {"status": "failed"}), ("write_error", True), ("complete", False)):
            with self.subTest(key=key):
                report = deepcopy(original)
                scenario = base_scenario()
                if key == "load":
                    scenario["calculation"][key] = value
                elif key in ("write_error", "complete"):
                    scenario["calculation"]["result_files"] = [{"name": "out", "size_bytes": 3, key: value}]
                    target = self.folder / "results" / "out"
                    target.parent.mkdir(exist_ok=True)
                    target.write_bytes(b"xxx")
                    item = file_evidence(target, root=self.folder, complete=True)
                    report["result_files"] = report["stages"][2]["result_files"] = [item]
                else:
                    scenario[key] = value
                atomic_json(scenario_path, scenario)
                # Without the binding this is a new input, not evidence against the old run.
                atomic_json(self.final, original)
                self.assertEqual(self.status()["freshness"], "stale")
                report["input_version"]["scenario_sha256"] = sha256_bytes(scenario_path.read_bytes())
                atomic_json(self.final, report)
                self.status(code="invalid_report")

    def test_repeated_command_cannot_have_incompatible_outcomes(self):
        write_project(self.root, project_id=SECRET, tests=[
            {"name": "first", "command": "control-42", "expect": "passed"},
            {"name": "second", "command": "control-42", "expect": "failed"},
        ])
        report = self.execute()
        tests = report["stages"][-1]
        self.assertEqual((tests["status"], self.status()["result"]), ("failed", "failed"))
        report.update(status="passed", exit_code=0)
        tests["status"] = "passed"
        tests["tests"][1].update(status="failed", expectation_met=True)
        for missing_version in (False, True):
            with self.subTest(missing_version=missing_version):
                if missing_version:
                    # The platform linkage still identifies a new-format run.
                    del report["input_version"], report["comparison"]
                atomic_json(self.final, report)
                self.status(code="invalid_report")

    def test_legacy_test_named_like_the_command_proves_it_was_found(self):
        write_project(self.root, project_id=SECRET, tests=[
            {"name": "first", "command": "control-42", "expect": "passed"},
            {"name": "control-42", "expect": "passed"},
        ])
        report = self.execute()
        platform, tests = report["stages"][-2:]
        legacy_report(report)
        del report["comparison"]
        atomic_json(self.final, report)
        self.assertEqual(self.status()["tests"], "passed")
        tests["tests"][0]["value"] = SECRET
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def check_shared_value_spelling(self, value, replacement):
        write_project(self.root, project_id=SECRET, tests=[
            dict(name="shared", expect="passed", expect_value=str(value)),
            dict(name="second", command="shared", expect="passed", expect_value=str(replacement)),
        ])
        report = self.execute(base_scenario(operations=[dict(name="shared", status="passed", value=value)]))
        self.assertEqual(self.status()["tests"], "failed")
        stage = report["stages"][-1]
        stage["tests"][1].update(value=replacement, value_met=True, expectation_met=True)
        stage.update(status="passed", reason=None)
        report.update(status="passed", exit_code=0, reason=None)
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        (self.root / "scenario.json").write_bytes(b"{}")
        self.status(code="invalid_report")
        legacy_report(report)
        del report["comparison"]
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_shared_signed_zero_after_scenario_edit(self):
        self.check_shared_value_spelling(-0.0, 0.0)

    def test_shared_object_order_after_scenario_edit(self):
        self.check_shared_value_spelling({"a": 1, "b": 2}, {"b": 2, "a": 1})

    def test_simulation_checks_values_against_only_the_saved_scenario(self):
        write_project(self.root, project_id=SECRET, tests=[
            {"name": "first", "command": "shared", "expect": "passed"},
            {"name": "second", "command": "shared", "expect": "passed"},
        ])
        scenario = base_scenario(operations=[{"name": "shared", "status": "passed", "value": 1}])
        report = self.execute(scenario)
        self.assertEqual(self.status()["tests"], "passed")
        first, second = report["stages"][-1]["tests"]
        for values in ((1, True), (True, True), (SECRET, SECRET)):
            with self.subTest(values=values):
                first["value"], second["value"] = values
                atomic_json(self.final, report)
                self.status(code="invalid_report")
        first["value"] = second["value"] = 1
        atomic_json(self.final, report)
        (self.root / "scenario.json").write_bytes(b"{")
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "stale"))
        second["value"] = True
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_resume_audit_missing_value_is_not_json_null(self):
        write_project(self.root, project_id=SECRET, tests=[
            dict(name="control-42", expect="passed", expect_value="None")])
        report = self.execute()
        self.assertEqual(self.status()["tests"], "failed")
        (self.root / "scenario.json").write_bytes(b"{}")
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            atomic_json(self.final, report)
            data = self.status()
            self.assertEqual((data["result"], data["freshness"]), ("failed", "unknown" if legacy else "stale"))
            saved = deepcopy(report)
            stage = saved["stages"][-1]
            row, = stage["tests"]
            row.update(value_met=True, expectation_met=True)
            stage.update(status="passed", reason=None)
            saved.update(status="passed", exit_code=0, reason=None)
            del row["value"]
            atomic_json(self.final, saved)
            with self.subTest(legacy=legacy):
                self.status(code="invalid_report")
        scenario = base_scenario(operations=[dict(name="control-42", status="passed", value=None)])
        self.execute(scenario, run_id="explicit-null")
        self.assertEqual(self.status("explicit-null")["result"], "passed")
        (self.root / "scenario.json").write_bytes(b"{}")
        self.assertEqual(self.status("explicit-null")["result"], "passed")

    def test_simulation_uses_operation_name_when_command_is_absent(self):
        write_project(self.root, project_id=SECRET, tests=[
            {"name": "first", "command": "shared", "expect": "passed"},
            {"name": "second", "command": "shared", "expect": "failed"},
        ])
        report = self.execute(base_scenario(operations=[{"name": "first", "status": "passed"},
                                                       {"name": "second", "status": "failed"}]))
        rows = report["stages"][-1]["tests"]
        self.assertEqual([row["operation_name"] for row in rows], ["first", "second"])
        self.assertEqual(self.status()["result"], "passed")
        (self.root / "scenario.json").write_bytes(b"{}")
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "stale"))
        del rows[1]["operation_name"]
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_legacy_shared_command_may_have_used_two_test_names(self):
        write_project(self.root, project_id=SECRET, tests=[
            {"name": "first", "command": "shared", "expect": "passed"},
            {"name": "second", "command": "shared", "expect": "failed"},
        ])
        scenario = base_scenario(operations=[{"name": "first", "status": "passed", "value": SECRET},
                                             {"name": "second", "status": "failed", "value": 2}])
        report = self.execute(scenario)
        self.assertEqual(self.status()["tests"], "passed")
        platform, tests = report["stages"][-2:]
        legacy_report(report)
        for comparison in (True, False):
            with self.subTest(comparison=comparison):
                if not comparison:
                    del report["comparison"]
                atomic_json(self.final, report)
                self.start()
                data = self.status()
                self.assertEqual((data["status"], data["stage"], data["exit_code"]), ("completed", "report", 0))
                self.assertIsNone(data["tests"])
                self.assertIsNone(data["result"])
                self.assertFalse(data["one_c_started"])
                self.assertEqual(data["freshness"], "unknown")
                self.assertEqual(data["input_version"]["source_sha256"], report["stages"][1]["source_sha256"])
                self.assertEqual(data["input_version"]["project_sha256"],
                                 report.get("comparison", {}).get("project_sha256"))
        tests["tests"][1]["expectation_met"] = False
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_recorded_hash_mismatch_keeps_blocked_but_replacement_is_rejected(self):
        scenario = base_scenario(result_files=[{"name": "r.csv", "size_bytes": 100, "fill": "a",
                                                "complete": True, "expected_sha256": "deadbeef"}])
        report = self.execute(scenario)
        item, = report["result_files"]
        self.assertIs(item["sha256_matches"], False)
        self.assertIs(item["complete"], False)
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("blocked", "skipped", 2))
        item["complete"] = True
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        item["complete"] = False
        atomic_json(self.final, report)
        (self.folder / item["path"]).write_bytes(b"b" * 100)
        self.status(code="invalid_report")

    def test_missing_metadata_kinds_prevent_platform_and_tests(self):
        check = {"sha256": "a" * 64, "same_as_build": False,
                 "missing": [{"control": SECRET, "object": SECRET}]}
        with patch.object(run77, "_stand_kinds", return_value=("metadata_missing_kinds", check)):
            self.execute(run_id="missing")
        data = self.status("missing")
        self.assertEqual((data["result"], data["tests"], data["platform_checked"]), ("blocked", "skipped", False))
        report = self.execute()
        report["stages"][2]["metadata_check"] = dict(check, missing=[])
        atomic_json(self.final, report)
        self.assertEqual(self.status()["result"], "passed")
        report["stages"][2]["metadata_check"] = check
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_timeout_screenshot_uses_its_own_directory(self):
        scenario = base_scenario(duration_s=120)
        scenario["screenshots"] = {"windows": [{"hwnd": 7, "pid": 4321, "desktop": "harness77_sim",
                                                "text": SECRET}]}
        report = self.execute(scenario)
        shot, = report["screenshots"]
        self.assertTrue(shot["captured"])
        data = self.status()
        self.assertEqual((data["result"], data["timeout_phase"]), ("blocked", "calculation"))
        path = self.folder / "screenshots" / shot["file"]["path"]
        shutil.copyfile(path, self.folder / path.name)
        path.write_bytes(bytes(path.stat().st_size))
        self.status(code="invalid_report")

    def visual_report(self, *, width=1, allowed=0, actual=b"abc", masked=False,
                      mask_caret=True, caret=None, baseline_caret=None):
        with self.project.open("a", encoding="utf-8") as profile:
            profile.write('[visual]\nbaselines="images"\n[[visual.checks]]\nname="sample"\nstate="open"\n')
            profile.write(f'max_diff_pixels={allowed}\n')
            profile.write(f'mask_caret={str(mask_caret).lower()}\n')
            if masked:
                profile.write('masks=[{x=0,y=0,width=1,height=1,reason="synthetic"}]\n')
        environment = dict.fromkeys(visual77.ENVIRONMENT_KEYS, SECRET)
        images = self.root / "images"
        images.mkdir()
        raw = visual77.encode_png(visual77.Image(width, 1, b"abc" * width))
        (images / "sample.png").write_bytes(raw)
        atomic_json(images / "sample.json", {
            "schema": visual77.BASELINE_SCHEMA, "schema_version": 1, "environment": environment,
            "check": "sample", "state": "open", "window": "form", "caret": baseline_caret,
            "image": {"sha256": sha256_bytes(raw)}})
        scenario = base_scenario()
        scenario["captures"] = [{"state": "open", "window": "form", "environment": environment, "caret": caret,
                                 "image": {"width": 1, "height": 1, "fill": list(actual)}}]
        return self.execute(scenario)

    def save_visual(self, report, check):
        # Bind both copies to the same updated bytes, including the evidence hash.
        path = self.folder / "visual" / "sample" / "result.json"
        atomic_json(path, {k: v for k, v in check.items() if k != "files"})
        check["files"]["result"] = file_evidence(path, root=self.folder, complete=True)
        visual = report["stages"][-1]
        if "inputs_sha256" in visual:
            visual["inputs_sha256"] = run77._visual_digest(visual["checks"], report["stages"][2]["captures"])
        atomic_json(self.final, report)

    def test_visual_consistency_different_sizes_even_within_tolerance(self):
        report = self.visual_report(width=2, allowed=1)
        visual = report["stages"][-1]
        check, = visual["checks"]
        self.assertEqual(check["size"], dict(baseline=[2, 1], actual=[1, 1], equal=False))
        self.assertEqual(check["diff_pixels"], 1)
        self.assertEqual(self.status()["result"], "failed")
        report["status"] = visual["status"] = check["status"] = "passed"
        report["exit_code"] = 0
        check["size"]["equal"] = True
        check.pop("reason", None)
        self.save_visual(report, check)
        self.status(code="invalid_report")

    def test_visual_consistency_permitted_difference(self):
        report = self.visual_report(allowed=1, actual=b"def")
        check, = report["stages"][-1]["checks"]
        self.assertEqual((check["diff_pixels"], check["max_channel_delta"]), (1, 3))
        self.assertEqual(self.status()["result"], "passed")
        check["diff_box"]["x"] = 1
        self.save_visual(report, check)
        self.status(code="invalid_report")

    def test_visual_consistency_mask(self):
        report = self.visual_report(actual=b"def", masked=True)
        check, = report["stages"][-1]["checks"]
        self.assertEqual((check["masked_pixels"], check["diff_pixels"]), (1, 0))
        self.assert_read_only()

    def test_visual_proof_undeclared_mask_cannot_hide_a_difference(self):
        report = self.visual_report(actual=b"def", mask_caret=False)
        visual = report["stages"][-1]
        check, = visual["checks"]
        self.assertEqual((self.status()["result"], check["diff_pixels"]), ("failed", 1))
        report["status"] = visual["status"] = check["status"] = "passed"
        report["exit_code"] = 0
        check.update(masked_pixels=1, diff_pixels=0, max_channel_delta=0, diff_box=None, reason=None)
        for x, reason in ((0, SECRET), (1, SECRET), (0, "system caret (capture)")):
            with self.subTest(x=x, reason=reason):
                check["masks"] = [dict(x=x, y=0, width=1, height=1, reason=reason)]
                self.save_visual(report, check)
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_visual_proof_masks_are_clipped_and_counted_once(self):
        caret = dict(x=-1, y=0, width=2, height=2)
        report = self.visual_report(actual=b"def", masked=True, caret=caret, baseline_caret=caret)
        check, = report["stages"][-1]["checks"]
        self.assertEqual((len(check["masks"]), check["masked_pixels"]), (3, 1))
        self.assertEqual(self.status()["result"], "passed")
        masks = check["masks"]
        for change in (dict(masked_pixels=0), dict(masks=masks[:-1]), dict(masks=masks[::-1]),
                       dict(masks=[masks[0], dict(masks[1], x=1), masks[2]])):
            with self.subTest(change=change):
                bad = deepcopy(report)
                altered = bad["stages"][-1]["checks"][0]
                altered.update(change)
                self.save_visual(bad, altered)
                self.status(code="invalid_report")

    def test_visual_proof_outside_mask_has_no_coverage(self):
        report = self.visual_report(caret=dict(x=1, y=0, width=1, height=1))
        check, = report["stages"][-1]["checks"]
        self.assertEqual((self.status()["result"], check["masked_pixels"]), ("passed", 0))
        check["masked_pixels"] = 1
        self.save_visual(report, check)
        self.status(code="invalid_report")

    def test_visual_proof_capture_metadata(self):
        report = self.visual_report()
        # Even without a separate digest or comparison with the simulation,
        # the project fingerprint authenticates the baseline environment.
        legacy_report(report)
        platform = report["stages"][2]
        capture, = platform["captures"]
        self.assertEqual(self.status()["result"], "passed")
        for key, value in (("environment", None), ("environment", dict(capture["environment"], window_dpi=192)),
                           ("width", 2), ("height", True), ("width", None)):
            with self.subTest(key=key, value=value):
                changed = dict(capture)
                if value is None:
                    del changed[key]
                else:
                    changed[key] = value
                platform["captures"] = [changed]
                atomic_json(self.final, report)
                self.status(code="invalid_report")

    def test_visual_proof_changed_baseline_record_is_stale(self):
        caret = dict(x=0, y=0, width=1, height=1)
        report = self.visual_report(actual=b"def", baseline_caret=caret)
        path = self.root / "images" / "sample.json"
        record = json.loads(path.read_bytes())
        record["environment"]["window_dpi"] = 192
        record["caret"] = None
        atomic_json(path, record)
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "stale"))
        visual = report["stages"][-1]
        self.assertIn("inputs_sha256", visual)
        visual["inputs_sha256"] = "0" * 64
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        legacy_report(report)
        atomic_json(self.final, report)
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["freshness"]), (None, "passed", "stale"))

    def test_visual_proof_caret_cannot_be_invented_by_the_report(self):
        report = self.visual_report(actual=b"def")
        visual = report["stages"][-1]
        check, = visual["checks"]
        report["status"] = visual["status"] = check["status"] = "passed"
        report["exit_code"] = 0
        check.update(masked_pixels=1, diff_pixels=0, max_channel_delta=0, diff_box=None, reason=None)
        caret = dict(x=0, y=0, width=1, height=1)
        for owner in ("baseline", "capture"):
            with self.subTest(owner=owner):
                if owner == "capture":
                    report["stages"][2]["captures"][0]["caret"] = caret
                check["masks"] = [dict(caret, reason=f"system caret ({owner})")]
                self.save_visual(report, check)
                self.status(code="invalid_report")

    def test_visual_consistency_counters_and_geometry(self):
        report = self.visual_report(allowed=1)
        check, = report["stages"][-1]["checks"]
        self.save_visual(report, check)
        self.assertEqual(self.status()["result"], "passed")
        for change in (dict(diff_pixels=-1), dict(diff_pixels=False), dict(pixels=2), dict(masked_pixels=-1),
                       dict(masked_pixels=2), dict(diff_pixels=1, masked_pixels=1), dict(max_channel_delta=256),
                       dict(diff_box=dict(x=0, y=0, width=1, height=1)),
                       dict(size=dict(baseline=[1, 1], actual=[True, 1], equal=True)),
                       dict(size=dict(baseline=[2, 1], actual=[2, 1], equal=True), pixels=2),
                       dict(tolerance=dict(channel=0, max_diff_pixels=2))):
            with self.subTest(change=change):
                bad = deepcopy(report)
                altered = bad["stages"][-1]["checks"][0]
                altered.update(change)
                self.save_visual(bad, altered)
                self.status(code="invalid_report")

    def test_resume_audit_required_visual_survives_source_edit(self):
        with self.project.open("a", encoding="utf-8") as profile:
            profile.write('[visual]\nbaselines="images"\n[[visual.checks]]\nname="sample"\nstate="open"\n')
        report = self.execute()
        self.assertEqual(report["stages"][-1]["status"], "blocked")
        self.assertEqual(self.status()["result"], "blocked")
        (self.root / "module.1s").write_bytes(b"// changed")
        self.start()
        for comparison in (True, False):
            if not comparison:
                del report["comparison"]
            atomic_json(self.final, report)
            data = self.status()
            self.assertEqual((data["result"], data["tests"], data["freshness"]), ("blocked", "passed", "stale"))
            saved = deepcopy(report)
            del saved["inputs"]["visual"]
            self.assertEqual(saved["stages"].pop()["stage"], "visual")
            saved.update(status="passed", reason=None, exit_code=0)
            atomic_json(self.final, saved)
            with self.subTest(comparison=comparison):
                self.status(code="invalid_report")

    def test_legacy_visual_fingerprint_survives_missing_comparison(self):
        report = self.visual_report()
        legacy_report(report)
        del report["comparison"]
        atomic_json(self.final, report)
        self.assertEqual(self.status()["freshness"], "unknown")
        images = self.root / "images"
        replacement = visual77.encode_png(visual77.Image(1, 1, b"xyz"))
        record = json.loads((images / "sample.json").read_bytes())
        record["image"]["sha256"] = sha256_bytes(replacement)
        (images / "sample.png").write_bytes(replacement)
        atomic_json(images / "sample.json", record)
        changed = self.status()
        self.assertEqual((changed["result"], changed["freshness"]), ("passed", "stale"))
        (images / "sample.png").unlink()
        self.assertEqual(self.status()["freshness"], "stale")

    def test_visual_result_must_match_the_capture_and_the_linked_report(self):
        report = self.visual_report()
        images = self.root / "images"
        raw = (images / "sample.png").read_bytes()
        self.assertEqual(self.status()["result"], "passed")
        (images / "sample.png").write_bytes(raw + b"x")
        self.assertEqual(self.status()["freshness"], "stale")
        (images / "sample.png").write_bytes(raw)
        bad = deepcopy(report)
        bad["stages"][2]["captures"] = []
        atomic_json(self.final, bad)
        self.status(code="invalid_report")
        bad = deepcopy(report)
        bad["stages"][-1]["checks"][0]["diff_pixels"] = 1
        atomic_json(self.final, bad)
        self.status(code="invalid_report")

    def test_in_flight_and_crash_without_progress_token(self):
        entered, release = threading.Event(), threading.Event()
        errors = []
        observe = run77.Observations.__call__

        def pause(stream, event):
            observe(stream, event)
            if event["phase"] == "calculation":
                entered.set()
                if not release.wait(MCP_TIMEOUT_S + 30):
                    raise AssertionError("reader stalled")
                raise InterruptedError

        def worker():
            try:
                self.execute()
            except InterruptedError:
                pass
            except Exception as error:
                errors.append(error)

        with patch.object(run77.Observations, "__call__", pause):
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                self.assertTrue(entered.wait(10))
                self.start()
                before = files(self.root)
                active = self.status()
                self.assertEqual(active["status"], "active")
                self.assertEqual((active["stage"], active["phase"]), ("platform_check", "calculation"))
                self.assertEqual(active["freshness"], "inputs_match")
                self.assertIsNone(active["tests"])
                self.assertEqual(files(self.root), before)
                self.assertEqual(self.independent(), active)
                self.assertEqual(files(self.root), before)
            finally:
                release.set()
                thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertFalse(errors)
        self.assertFalse(self.final.exists())
        with (self.folder / "observations.jsonl").open("ab") as stream:
            stream.write(b'{"run_id":"alien","phase":"cancel"}' + b"\n")
            stream.write(json.dumps({"run_id": ID, "phase": "shutdown"}).encode())
        self.start()
        data = self.status()
        self.assertEqual((data["status"], data["phase"]), ("interrupted", "calculation"))
        self.assertIsNone(data["result"])
        self.assertIsNone(data["cancelled"])
        self.assertEqual(self.independent(), data)
        (self.folder / "run.owner").unlink()
        self.assertEqual(self.status()["status"], "unknown")
        (self.root / "module.1s").write_bytes(b"new")
        self.assertEqual(self.status()["freshness"], "stale")

    def independent(self, root=None, *, code=None):
        root = root or self.root
        before = files(root)
        env = dict(os.environ, HARNESS77_LOCAL_CONFIG="", PYTHONPATH=str(Path(mcp77.__file__).resolve().parents[1]))
        payload = (request(1, "initialize", protocolVersion="2025-06-18", capabilities={},
                           clientInfo={"name": "synthetic", "version": "1"})
                   + b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
                   + request(2, "tools/list")
                   + request(3, "tools/call", name="run-status", arguments={"run_id": ID})
                   + request(4, "tools/call", name="run-status", arguments={"run_id": ID}))
        child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", "harness77", "mcp"],
                               cwd=root, input=payload, env=env, capture_output=True, timeout=MCP_TIMEOUT_S)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(files(root), before)
        self.assertNotIn(SECRET.encode(), child.stderr + child.stdout)
        replies = [json.loads(line) for line in child.stdout.splitlines()]
        self.assertCountEqual([r["id"] for r in replies], [1, 2, 3, 4])
        init, tools, answer, repeated = [r["result"] for r in sorted(replies, key=lambda row: row["id"])]
        self.assertEqual(answer, repeated)
        self.assertIn("run-status", init["instructions"])
        self.assertIn("run-status", [t["name"] for t in tools["tools"]])
        self.assertEqual(answer["isError"], code is not None)
        self.assertEqual(answer["structuredContent"]["code"], code)
        self.assertEqual(answer["structuredContent"], json.loads(answer["content"][0]["text"]))
        return answer["structuredContent"]

    def test_other_roots_and_live_permission(self):
        self.assertEqual(self.independent(code="not_found"), self.status(code="not_found"))
        self.execute()
        self.status("missing", code="not_found")
        other = self.root.parent / "other"
        project, stand, config = project_at(other, base_scenario(operations=[]))
        foreign = other / ".artifacts" / "runs"
        run(project, stand, foreign, run_id=ID)
        self.assertEqual(self.status()["result"], "passed")
        other_status = run_status77.read_status(other, ID)
        self.assertEqual(other_status["result"], "blocked")
        self.assertEqual(other_status, self.independent(other))
        self.start(self.config)
        self.status(code="not_found")
        run(self.project, self.stand, self.config.parent / "results", run_id=ID)
        self.assertEqual(self.status()["result"], "passed")
        self.start(config)
        self.status(code="foreign_activation")
        self.start()
        shutil.copyfile(foreign / ID / "run.json", self.final)
        self.assertEqual(self.independent(code="not_found"), self.status(code="not_found"))
        copied = json.loads(self.final.read_bytes())
        copied["run_dir"] = str(self.folder)
        atomic_json(self.final, copied)
        self.status(code="not_found")
        self.config.write_text("{}", encoding="utf-8")
        self.status(code="config_invalid")
        (self.root / "harness77.txt").unlink()
        self.status("../" + SECRET, code="disabled")

    def test_reject_invalid_arguments(self):
        bad = ["", ".", "..", 42, True, None, ["."], {}, "C:run", "a/b", "..\\x", "/a", "con", "a:",
               "a.", "a ", "a\x00", "\ud800", "x" * 256]
        for value in bad:
            with self.subTest(value=value):
                self.status(value, code="invalid_arguments")
        for args in (None, {}, {"run_id": ID, "root": SECRET}, [SECRET]):
            result = self.rpc("tools/call", name="run-status", arguments=args)
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["code"], "invalid_arguments")
            self.assertNotIn(SECRET, str(result))

    def test_final_wins_and_no_side_effects(self):
        self.execute(base_scenario(result_files=[{"name": SECRET, "size_bytes": 1234}]))
        self.assert_read_only()

    def test_cold_worker_does_not_attempt_bytecode_writes(self):
        # Start with -B, then enable caching only under the write interceptor.
        # -S avoids .pth processing warming up utf_8_sig before server startup.
        # An empty prefix makes even an import cached elsewhere observable.
        probe = b"""
from importlib.machinery import SourceFileLoader
import io, json, sys
from harness77.mcp77 import Server

out = io.BytesIO()
server = Server(io.BytesIO(), out)
def rpc(i, method, **params):
    offset = out.tell()
    server._handle(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)).encode())
    for worker in server.workers:
        worker.join(timeout=10)
        assert not worker.is_alive()
    return json.loads(out.getvalue()[offset:])["result"]

rpc(1, "initialize", protocolVersion="2025-06-18")
server._handle(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
assert any(t["name"] == "run-status" for t in rpc(2, "tools/list")["tools"])
attempts = []
original = SourceFileLoader.set_data
try:
    SourceFileLoader.set_data = lambda loader, *a, **kw: attempts.append([i, loader.name])
    sys.dont_write_bytecode = False
    for i in (3, 4):
        reply = rpc(i, "tools/call", name="run-status", arguments={"run_id": sys.argv[1]})
        assert not sys.dont_write_bytecode
        assert not reply["isError"] and reply["structuredContent"]["result"] == "passed"
finally:
    sys.dont_write_bytecode = True
    SourceFileLoader.set_data = original
print(json.dumps(attempts))
"""
        source = self.root / "module.1s"
        text = source.read_text(encoding="utf-8")
        profile = self.project.read_text(encoding="utf-8")
        for encoding in ("utf-8", "utf-16", "cp866"):
            with self.subTest(encoding=encoding):
                if encoding == "cp866":
                    self.project.write_text(profile.replace("[build]", '[build]\nencoding="cp866"'), encoding="utf-8")
                    source.write_bytes(b"// ASCII\n")
                else:
                    source.write_bytes(text.encode(encoding))
                self.assertEqual(self.execute(run_id=encoding)["status"], "passed")
                before = files(self.root)
                env = dict(os.environ, HARNESS77_LOCAL_CONFIG="", PYTHONPYCACHEPREFIX=str(self.root / "cache"),
                           PYTHONPATH=str(Path(mcp77.__file__).resolve().parents[1]))
                child = subprocess.run([sys.executable, "-B", "-X", "utf8", "-S", "-", encoding],
                                       input=probe, cwd=self.root, env=env, capture_output=True, timeout=MCP_TIMEOUT_S)
                self.assertEqual(child.returncode, 0)
                self.assertNotIn(SECRET.encode(), child.stdout + child.stderr)
                self.assertEqual(files(self.root), before)
                self.assertEqual(json.loads(child.stdout), [])

    def test_saved_md_and_session_log_are_read_only(self):
        self.with_session_events(LOG_LINE.replace("{(3)", "{Документ.Прочий.Модуль Документа(3)")
                                 .replace("Ожидается выражение", SECRET))
        self.assert_read_only()

    def assert_read_only(self):
        (self.folder / "run-progress.json").write_bytes(b"broken")
        before = files(self.root)
        accesses = []
        original_open = project_status77._open_fd

        def opened(parent, name, **kwargs):
            accesses.append(name)
            return original_open(parent, name, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(patch.object(project_status77, "_open_fd", opened))
            traps = [stack.enter_context(patch(name, side_effect=AssertionError(SECRET))) for name in (
                "subprocess.Popen", "socket.socket", "socket.gethostname", "socket.getaddrinfo", "os.system",
                "harness77.history_inputs77.stand_digest", "harness77.history_inputs77.revision",
                "harness77.history_inputs77._git", "harness77.local_launcher77.Local.prepare",
                "harness77.native77.NativeBackend.run", "harness77.native_runtime77.inspect_runtime",
                "harness77.basecopy77.open_in_1c", "harness77.local_launcher77.Local.bindings",
                "harness77.basecopy77.session_log", "harness77.basecopy77.copy_paths", "harness77.md77.build",
                "harness77.run77.execute", "harness77.suite77.execute", "harness77.mcp77.Server._execute",
                "harness77.backends77.load_backend", "harness77.backends77.SimulationBackend.run",
                "harness77.report77.atomic_json", "pathlib.Path.write_bytes", "pathlib.Path.write_text",
                "os.mkdir", "os.replace", "os.remove", "os.unlink", "os.rename", "os.utime")]
            for name, original in (("builtins.open", open), ("io.open", io.open), ("os.open", os.open)):
                def check(path, mode="r", *args, _open=original, **kwargs):
                    if isinstance(mode, int):
                        unsafe = mode & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_TRUNC | os.O_CREAT)
                    else:
                        unsafe = any(flag in mode for flag in "+wax")
                    if unsafe:
                        accesses.append("write")
                        raise AssertionError(SECRET)
                    return _open(path, mode, *args, **kwargs)

                stack.enter_context(patch(name, check))
            original_fdopen = os.fdopen

            def readonly(fd, mode, **kwargs):
                self.assertIn(mode, ("r", "rb"))
                return original_fdopen(fd, mode, **kwargs)

            stack.enter_context(patch("os.fdopen", readonly))
            a = self.status()
            self.assertEqual(a["result"], "passed")
            self.assertEqual(a, self.status())
            for trap in traps:
                trap.assert_not_called()
        self.assertNotIn("excluded-base", accesses)
        self.assertNotIn("excluded-copy", accesses)
        self.assertNotIn("write", accesses)
        self.assertNotIn("run-progress.json", accesses)
        self.assertEqual(a, self.independent())
        self.assertEqual(files(self.root), before)

    def test_content_fingerprints_and_nested_files(self):
        (self.root / "setup.1s").write_text("Возврат 1;", encoding="utf-8")
        (self.root / "steps.json").write_bytes(b'[{"action":"secret"}]')
        (self.root / "expected.json").write_bytes(b'42')
        (self.root / "global.1s").write_bytes(b"// common")
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        text = text.replace("[deadlines]", 'expect_json_file="expected.json"\n[deadlines]')
        text += ('[platform.parameters]\nsteps_file="steps.json"\nfixture_setup_file="setup.1s"\n'
                 '[analysis]\nglobals=["global.1s"]\n')
        self.project.write_text(text, encoding="utf-8")
        self.execute()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        for name in ("module.1s", "form.ert", "global.1s", "project.toml", "stand.toml",
                     "scenario.json", "setup.1s", "steps.json", "expected.json"):
            with self.subTest(name=name):
                path = self.root / name
                content = path.read_bytes()
                path.write_bytes(content + b" ")
                stale = self.status()
                self.assertEqual((stale["freshness"], stale["result"]), ("stale", "passed"))
                path.write_bytes(content)
        self.assertEqual(self.status()["freshness"], "inputs_match")
        (self.folder / "input-files" / "steps.json").write_bytes(b"[]")
        self.status(code="invalid_report")

    def archived_inputs(self):
        # Only the second test has a file. Its number is independent of the
        # position of the snapshot among the input and result files.
        write_project(self.root, project_id=SECRET, tests=(
            ("control-42", "passed"), dict(name="second", expect="passed", expect_json_file="expected.json")))
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nsteps_file="steps.json"\n', encoding="utf-8")
        (self.root / "steps.json").write_bytes(b'[\r\n {"choose":"Product", "text":"item"}\r]')
        (self.root / "expected.json").write_bytes(b'{\r\n "amount": 41\r}\r\n')
        return self.execute(base_scenario(operations=[
            dict(name="control-42", status="passed", value="42"),
            dict(name="second", status="passed", value='{"amount":42}')]))

    def test_resume_archived_json_binds_failed_expectation_even_without_project_match(self):
        report = self.archived_inputs()
        self.start()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        expected = self.folder / "input-files/test-0002.expected.json"
        actual = self.folder / "structured/test-0002.actual.json"
        archived = expected.read_bytes(), actual.read_bytes()
        self.assertNotEqual(json.loads(archived[0]), json.loads(archived[1]))
        source = self.root / "module.1s"
        original = source.read_bytes()
        for legacy in (False, True):
            for changed in (False, True):
                saved = deepcopy(report)
                if legacy:
                    legacy_report(saved)
                if changed:
                    source.write_bytes(b"// changed")
                else:
                    source.write_bytes(original)
                    del saved["comparison"]
                with self.subTest(legacy=legacy, changed=changed):
                    atomic_json(self.final, saved)
                    data = self.status()
                    self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("failed", "failed", 1))
                    self.assertEqual(data["freshness"], "stale" if changed else "unknown")
                    stage = saved["stages"][-1]
                    row = stage["tests"][1]
                    self.assertEqual(row["expect_json"], '{\n "amount": 41\n}\n')
                    row["expect_json"] = saved["inputs"]["tests"][1]["expect_json"] = archived[1].decode()
                    row["structured"].update(status="passed", difference_count=0, differences=[], diagnostics=[])
                    row.update(expectation_met=True, diagnostics=[])
                    stage.update(status="passed", reason=None)
                    saved.update(status="passed", exit_code=0, reason=None)
                    atomic_json(self.final, saved)
                    self.status(code="invalid_report")
                    # Dropping both references would otherwise make the
                    # substituted expectation look like an inline declaration.
                    del saved["inputs"]["json_files"][1], saved["result_files"][1]
                    atomic_json(self.final, saved)
                    self.status(code="invalid_report")
                    self.assertEqual((expected.read_bytes(), actual.read_bytes()), archived)
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_resume_inline_expectation_next_to_changed_file_inputs(self):
        report = self.archived_inputs()
        del report["comparison"]
        (self.root / "expected.json").write_bytes(b'{"amount":42}')
        (self.root / "steps.json").write_bytes(b'[{"choose":"Product","cancel":true}]')
        atomic_json(self.final, report)
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("failed", "stale"))
        for index, change in ((0, dict(expect_value="42")), (1, dict(json_labels={}))):
            with self.subTest(index=index):
                saved = deepcopy(report)
                saved["inputs"]["tests"][index].update(change)
                saved["stages"][-1]["tests"][index].update(change)
                atomic_json(self.final, saved)
                self.status(code="invalid_report")
        # Neither deleting the snapshot nor removing the inventory makes
        # a file declaration in an unchanged TOML an inline one.
        (self.folder / "input-files/test-0002.expected.json").unlink()
        del report["inputs"]["json_files"][1], report["result_files"][1]
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_resume_archived_steps_and_json_index_bind_effective_inputs(self):
        report = self.archived_inputs()
        del report["comparison"]
        # The current file now matches the answer. Only the historical
        # snapshot is relevant when checking the saved verdict.
        (self.root / "expected.json").write_bytes(b'{"amount":42}')
        atomic_json(self.final, report)
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("failed", "stale"))
        for change in ("steps", "role", "boolean index", "out of range", "duplicate", "whitespace"):
            with self.subTest(change=change):
                saved = deepcopy(report)
                inputs = saved["inputs"]
                if change == "steps":
                    inputs["parameters"]["steps"][0] = {"choose": "Product", "cancel": True}
                elif change == "duplicate":
                    inputs["json_files"].append(inputs["json_files"][1])
                    saved["result_files"].insert(2, saved["result_files"][1])
                elif change == "whitespace":
                    for test in (inputs["tests"][1], saved["stages"][-1]["tests"][1]):
                        test["expect_json"] = '{"amount":41}'
                else:
                    for item in (inputs["json_files"][1], saved["result_files"][1]):
                        if change == "role":
                            item["role"] = SECRET
                        else:
                            item["test_index"] = True if change == "boolean index" else 2
                atomic_json(self.final, saved)
                self.status(code="invalid_report")

    def test_resume_archived_fixture_text_and_inventory(self):
        (self.root / "fixture.1s").write_bytes(b"// input\r\nreturn 1;\r")
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 4")
        self.project.write_text(text + '[platform.parameters]\nfixture_setup_file="fixture.1s"\n', encoding="utf-8")
        report = self.execute()
        self.assert_read_only()
        del report["comparison"]
        (self.root / "fixture.1s").write_bytes(b"// new input")
        atomic_json(self.final, report)
        self.assertEqual(self.status()["freshness"], "stale")
        report["inputs"]["parameters"]["fixture_setup"] = "// new input"
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        del report["inputs"]["fixture_files"], report["result_files"][0]
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_module_directory_changes_and_copy_exclusion(self):
        with self.project.open("a", encoding="utf-8") as file:
            file.write('[configuration]\nmodules="modules"\n')
        with self.stand.open("a", encoding="utf-8") as file:
            file.write('copy_path="excluded-copy"\n')
        sub = self.root / "modules" / "sub"
        sub.mkdir(parents=True)
        source = sub / "module.1s"
        source.write_bytes(b"//one")
        # The synthetic stand has no MD. Configuration is correctly blocked.
        self.execute()
        before = self.status()
        self.assertEqual((before["result"], before["freshness"]), ("blocked", "inputs_match"))
        source.write_bytes(b"//two")
        self.assertEqual(self.status()["freshness"], "stale")
        self.project.write_text(self.project.read_text(encoding="utf-8").replace('"modules"', '"excluded-copy"'),
                                encoding="utf-8")
        self.status(code="base_input")

    def test_structured_evidence_is_bound_to_operation_and_run(self):
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 2")
        self.project.write_text(text.replace("[deadlines]", 'expect_json = "42"\n[deadlines]'), encoding="utf-8")
        report = self.execute()
        self.assertEqual(self.status()["tests"], "passed")
        for key, replacement in (("run_id", "alien"), ("operation", SECRET), ("path", "scenario.json")):
            with self.subTest(key=key):
                bad = deepcopy(report)
                stage = bad["stages"][-1]
                for item in (stage["tests"][0]["structured"]["result"], stage["evidence"][0], bad["result_files"][0]):
                    item[key] = replacement
                atomic_json(self.final, bad)
                self.status(code="invalid_report")
        atomic_json(self.final, report)
        (self.folder / report["result_files"][0]["path"]).write_bytes(b"41")
        self.status(code="invalid_report")
        for value, expected in (("41", "failed"), ("{", "blocked")):
            scenario = base_scenario(operations=[{"name": "control-42", "status": "passed", "value": value}])
            self.execute(scenario, run_id=expected)
            self.assertEqual(self.status(expected)["tests"], expected)

    def test_empty_structured_result_preserves_blocked_and_checks_hash(self):
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 2")
        self.project.write_text(text.replace("[deadlines]", 'expect_json = "42"\n[deadlines]'), encoding="utf-8")
        scenario = base_scenario(operations=[{"name": "control-42", "status": "passed", "value": ""}])
        report = self.execute(scenario)
        structured = report["stages"][-1]["tests"][0]["structured"]
        self.assertEqual(structured["diagnostics"][0]["code"], "json_result_missing")
        item = structured["result"]
        self.assertEqual((item["size_bytes"], item["sha256"]), (0, sha256_bytes(b"")))
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("blocked", "blocked", 2))
        item["sha256"] = "f" * 64
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        item["sha256"] = sha256_bytes(b"")
        atomic_json(self.final, report)
        (self.folder / item["path"]).write_bytes(b"42")
        self.status(code="invalid_report")

    def test_structured_diagnostics_follow_the_operation_in_order(self):
        text = self.project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 2")
        self.project.write_text(text.replace("[deadlines]", 'expect_json = "42"\n[deadlines]'), encoding="utf-8")
        for number, value in (("passed", "42"), ("failed", "41"), ("blocked", "{")):
            with self.subTest(result=number):
                command = dict(name="control-42", status="passed", value=value, diagnostics=[{"message": SECRET}])
                report = self.execute(base_scenario(operations=[command]), run_id=number)
                self.assertEqual(self.status(number)["tests"], number)
                row = report["stages"][-1]["tests"][0]
                row["diagnostics"] = row["diagnostics"][1:]
                atomic_json(self.runs / number / "run.json", report)
                self.status(number, code="invalid_report")
                if number == "passed":
                    row["structured"]["diagnostics"] = [{"message": SECRET}]
                    row["diagnostics"] = command["diagnostics"] + row["structured"]["diagnostics"]
                    atomic_json(self.runs / number / "run.json", report)
                    self.status(number, code="invalid_report")

    def test_malformed_reports_and_replaced_evidence(self):
        report = self.execute(base_scenario(result_files=[{"name": "output", "size_bytes": 20}]))
        for bad in (b"{", b"{}", b'{"status":"passed","status":"passed"}', b"\xff"):
            self.final.write_bytes(bad)
            result = self.status(code="invalid_report" if bad != b"{}" else "not_found")
            if bad == b"{":
                self.assertEqual(self.independent(code="invalid_report"), result)
        for keys, value in (
            (("tool",), SECRET), (("operation",), "suite"), (("schema_version",), True),
            (("status",), "failed"), (("exit_code",), True), (("stages", 0, "required"), False),
            (("stages", 1, "source_sha256"), "a" * 64), (("stages", 1, "template_sha256"), "b" * 64),
            (("stages", 1, "status"), "blocked"), (("stages", 2, "status"), "skipped"),
            (("stages", 2, "ert_sha256"), "a" * 64), (("stages", 2, "run_id"), "other"),
            (("stages", 2, "linkage_ok"), False), (("stages", 3, "tests"), []),
            (("stages", 3, "tests", 0, "expectation_met"), False),
            (("artifact", "size_bytes"), 7), (("artifact", "sha256"), "f" * 64),
            (("artifact", "complete"), False), (("artifact", "path"), "../module.1s"),
            (("result_files", 0, "run_id"), "foreign"), (("result_files", 0, "complete"), False),
            (("result_files", 0, "size_bytes"), 8), (("result_files", 0, "sha256"), "0" * 64),
            (("result_files", 0, "path"), "../output"),
            (("platform_checked",), True), (("cancelled",), True), (("timeout_phase",), SECRET),
        ):
            with self.subTest(keys=keys):
                data = deepcopy(report)
                target = data
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                atomic_json(self.final, data)
                self.status(code="invalid_report")
        atomic_json(self.final, dict(report, run_id="other"))
        self.status(code="not_found")
        atomic_json(self.final, report)
        output = self.folder / "results" / "output"
        output.write_bytes(b"y" * 20)
        self.status(code="invalid_report")
        output.write_bytes(b"x" * 20)
        ert = self.folder / report["artifact"]["path"]
        ert.write_bytes(bytes(ert.stat().st_size))
        self.status(code="invalid_report")

    def test_missing_or_contradictory_success_evidence(self):
        report = self.execute(base_scenario(result_files=[{"name": "data", "size_bytes": 12}]))
        for key in ("cancelled", "timeout_phase", "shutdown", "backend"):
            with self.subTest(key=key):
                bad = deepcopy(report)
                del bad["stages"][2][key]
                atomic_json(self.final, bad)
                self.status(code="invalid_report")
        bad = deepcopy(report)
        bad["result_files"][0] = bad["stages"][2]["result_files"][0] = bad["artifact"]
        atomic_json(self.final, bad)
        self.status(code="invalid_report")
        bad = deepcopy(report)
        bad["inputs"]["source"]["sha256"] = "b" * 64
        bad["comparison"]["project_sha256"] = "c" * 64
        atomic_json(self.final, bad)
        self.status(code="not_found")
        # Changing the actual profile can legitimately select a new source.
        atomic_json(self.final, report)
        shutil.copyfile(self.root / "module.1s", self.root / "other.1s")
        self.project.write_text(self.project.read_text(encoding="utf-8").replace("module.1s", "other.1s"),
                                encoding="utf-8")
        self.assertEqual(self.status()["freshness"], "stale")

    def test_duplicate_evidence_does_not_coerce_json_types(self):
        self.execute(base_scenario(result_files=[{"name": "one", "size_bytes": 1}]))
        self.assertEqual(self.status()["result"], "passed")
        # Decode from disk so the duplicate records are independent objects.
        report = json.loads(self.final.read_bytes())
        for key, value in (("complete", 1), ("exists", 1), ("size_bytes", True), ("size_bytes", 1.0)):
            with self.subTest(key=key, value=value):
                bad = deepcopy(report)
                item = bad["result_files"][0] if key == "size_bytes" else bad["artifact"]
                item[key] = value
                atomic_json(self.final, bad)
                self.status(code="invalid_report")

    def test_links_and_replacement_during_open(self):
        self.execute()
        duplicate = self.root / "duplicate"
        os.link(self.final, duplicate)
        self.status(code="unsafe_path")
        duplicate.unlink()
        original = project_status77._InputPath.open
        switched = []

        def replace(path, *args, **kwargs):
            if path.name == "run.json" and not switched:
                switched.append(True)
                shutil.copyfile(self.final, duplicate)
                duplicate.replace(self.final)
            return original(path, *args, **kwargs)

        with patch.object(project_status77._InputPath, "open", replace):
            result = self.rpc("tools/call", name="run-status", arguments={"run_id": ID})
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["code"], "input_changed")
        self.assertEqual(switched, [True])
        self.assertEqual(self.status()["result"], "passed")

    def test_replacing_already_read_input_or_revoking_permission_blocks_the_reply(self):
        self.execute()
        confirm = run_status77._Snapshot.confirm
        for name in ("module.1s", "harness77.txt"):
            with self.subTest(name=name):
                path = self.root / name
                original = path.read_bytes()

                def change_after_read(snapshot, root):
                    if name == "harness77.txt":
                        path.unlink()
                    else:
                        alternate = self.root / "replacement"
                        alternate.write_bytes(b"changed")
                        alternate.replace(path)
                    confirm(snapshot, root)

                with patch.object(run_status77._Snapshot, "confirm", change_after_read):
                    reply = self.rpc("tools/call", name="run-status", arguments={"run_id": ID})
                self.assertTrue(reply["isError"])
                self.assertEqual(reply["structuredContent"], run_status77.status_result("input_changed"))
                path.write_bytes(original)
                self.assertEqual(self.status()["freshness"], "inputs_match")

    def test_linked_directory_and_bound_inputs(self):
        self.execute()
        moved = self.root / "moved"
        self.folder.rename(moved)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(moved), str(self.folder))
            self.addCleanup(self.folder.rmdir)
        else:
            self.folder.symlink_to(moved, target_is_directory=True)
        self.status(code="unsafe_path")
        for target, code in (("../../" + SECRET, "unsafe_path"), ("excluded-base/file", "base_input")):
            text = self.project.read_text(encoding="utf-8")
            self.project.write_text(text.replace("module.1s", target), encoding="utf-8")
            self.status(code=code)
            self.project.write_text(text, encoding="utf-8")

    def test_import_is_not_a_launch(self):
        self.stand.write_text('schema_version=1\n[stand]\nname="test"\nbackend="import"\n'
                              'import_protocol="saved.txt"\n[stand.base]\npath="excluded-base"\n', encoding="utf-8")
        saved = self.root / "saved.txt"
        saved.write_bytes(b"synthetic")
        report = self.execute()
        result = self.status()
        self.assertEqual(result["result"], "blocked")
        self.assertIs(result["one_c_started"], False)
        self.assertIs(result["platform_checked"], False)
        saved.write_bytes(b"changed")
        self.assertEqual(self.status()["freshness"], "stale")
        legacy_report(report)
        report.pop("comparison")
        atomic_json(self.final, report)
        legacy = self.status()
        self.assertEqual(legacy["input_version"]["protocol_sha256"], sha256_bytes(b"synthetic"))
        self.assertEqual(legacy["freshness"], "stale")

    def configuration_profile(self):
        fake_base(self.root / "excluded-base")
        modules = self.root / "modules"
        modules.mkdir()
        (modules / "ГлобальныйМодуль.1s").write_text(GLOBAL, encoding="utf-8", newline="")
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nmodules="modules"\n')
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path="excluded-copy"\n')

    def native_records(self, scenario=None, *, configuration=False, runtime=None):
        # Start with a simulation and only construct serialized launcher evidence.
        copy = ""
        if configuration:
            if scenario:
                write_sim_stand(self.root, scenario, name=SECRET, base="excluded-base")
            self.configuration_profile()
            copy = 'copy_path="excluded-copy"\n'
        report = self.execute(None if configuration else scenario)
        adapter = f'runtime="{runtime}"' if runtime else 'launcher="fake"'
        self.stand.write_text('schema_version=1\n[stand]\nname="synthetic"\nbackend="native"\n'
                              f'{adapter}\n[stand.paths]\nexe="fake"\n[stand.base]\npath="excluded-base"\n' + copy,
                              encoding="utf-8")
        stand = config77.load_stand(self.stand)
        report["comparison"]["stand"] = stand.public()
        report["platform"] = dict(stand.public(), base=stand.base.name)
        if configuration:
            report["platform"]["base_usage"] = "copy-per-run"
        report["comparison"]["stand_sha256"] = None
        report["input_version"] = run77._input_version(config77.load_project(self.project), stand)
        platform = report["stages"][-2]
        del platform["simulation_phase_ends_s"]
        # NativeBackend defaults to {} when a launcher omits its durations.
        # The simulation's shutdown phase did not occur in this saved session.
        platform["phase_durations_s"] = {}
        report["platform_checked"] = platform["platform_checked"] = True
        platform["backend"] = "native"
        protocol = {key: platform[key] for key in ("run_id", "ert_sha256", "load", "shutdown", "platform_checked",
                                                    "status", "cancelled", "timeout_phase", "open")}
        protocol["operations"] = (scenario or base_scenario())["calculation"]["operations"]
        protocol["result_files"] = deepcopy(platform["result_files"])
        path = self.folder / "platform-result.json"

        def save():
            atomic_json(path, protocol)
            report["platform_protocol"] = file_evidence(path, root=self.folder, complete=True)
            atomic_json(self.final, report)

        save()
        return report, protocol, save

    def launcher_records(self):
        # Only serialized evidence of the built-in adapter. Never run the native backend.
        write_project(self.root, project_id=SECRET, tests=(("execute", "passed"),))
        operations = [{"name": name, "status": "passed", "diagnostics": []} for name in ("check", "execute")]
        report, protocol, save = self.native_records(base_scenario(operations=operations),
                                                     configuration=True, runtime="headless")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        platform = report["stages"][-2]
        effective = report["platform"]["deadlines_effective"] = deepcopy(report["deadlines"])
        protocol["platform_identity"] = {"deadlines_effective": effective}
        protocol["native_timeout_phase"] = None
        fingerprint = {"root": TITLES, "present": True, "values": 2, "sha256": "a" * 64}
        platform["base_list"] = protocol["base_list"] = {
            "before": fingerprint, "after": dict(fingerprint), "unchanged": True}
        platform["open"] = protocol["open"] = {
            "deadline_s": 30, "startup_deadline_s": 30, "reindex_expected": False,
            "registration_wait": {"acquired": True, "elapsed_s": 1.0, "contended": False,
                                  "contention_elapsed_s": 0.0},
            "startup": {"schema_version": 1, "run_id": ID, "events": [], "status": "ready"}}
        save()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        return report, platform, protocol, save

    def test_launcher_separate_startup_must_match_even_after_success(self):
        report, platform, protocol, save = self.launcher_records()
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        trace = protocol["open"]["startup"]
        trace["events"] = [{"stage": "server_owned", "pid": 123, "ownership_verified": True}]
        save()
        atomic_json(path, trace)
        self.assert_read_only()
        for changes in ({"status": "cancelled"}, {"status": "blocked", "error": "open deadline " + SECRET},
                        {"error": SECRET}, {"run_id": "foreign"}, {"schema_version": True},
                        {"events": [dict(trace["events"][0], pid=124)]}):
            with self.subTest(keys=list(changes)):
                atomic_json(path, dict(trace, **changes))
                data = self.status(code="invalid_report")
                self.assertIsNone(data["one_c_started"])
                self.assertEqual(data["cleanup"]["status"], "unknown")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        # Even without an embedded copy the separate record is evidence.
        del platform["open"]["startup"]
        save()
        atomic_json(path, dict(trace, status="cancelled"))
        self.status(code="invalid_report")

    def test_launcher_ownership_cannot_contradict_checked_session(self):
        report, platform, protocol, save = self.launcher_records()
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        trace = protocol["open"]["startup"]
        debugger = {"stage": "debugger_created", "pid": 111}
        owned = {"stage": "server_owned", "pid": 123, "ownership_verified": True, "parent_pid": 111,
                 "creation_filetime": 21, "debugger_creation_filetime": 20}
        trace["events"] = [debugger, owned]
        save()
        atomic_json(path, trace)
        self.assertIs(self.status()["one_c_started"], True)
        for events in ([dict(owned, ownership_verified=False)], [dict(owned, ownership_verified=1)],
                       [dict(owned, pid=True)], [dict(owned, pid=0)], [owned, dict(owned, pid=456)],
                       [debugger, dict(owned, parent_pid=101)], [dict(owned, creation_filetime=0)],
                       [dict(owned, debugger_creation_filetime=22)]):
            with self.subTest(events=events):
                trace["events"] = events
                save()
                atomic_json(path, trace)
                self.status(code="invalid_report")

    def test_launcher_proxy_identifies_the_owned_process(self):
        report, platform, protocol, save = self.launcher_records()
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        trace = protocol["open"]["startup"]
        server = dict(stage="server_owned", pid=123, ownership_verified=True, parent_pid=111)
        client = dict(stage="client_created", pid=222)
        proxy = dict(stage="proxy_verified", pid=123, tid=333)
        trace["events"] = [server, client, proxy]
        save()
        atomic_json(path, trace)
        self.assertIs(self.status()["one_c_started"], True)
        for events in ([server, client, dict(proxy, pid=222)], [server, dict(proxy, pid=123.0)],
                       [server, dict(proxy, tid=True)], [server, dict(proxy, tid=0)],
                       [server, client, dict(proxy, tid=65535)],
                       [server, client, proxy, proxy], [proxy, server], [server, dict(client, pid=123), proxy]):
            with self.subTest(events=events):
                trace["events"] = events
                save()
                atomic_json(path, trace)
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_launcher_blocked_publication_can_leave_preceding_trace(self):
        report, platform, protocol, save = self.blocked_records()
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        previous = {"schema_version": 1, "run_id": ID, "events": [{"stage": "debugger_created", "pid": 111}],
                    "status": "waiting"}
        atomic_json(path, previous)
        trace = dict(previous, status="blocked", publication_error=SECRET, error=SECRET,
                     events=previous["events"] + [{"stage": "server_owned", "pid": 123,
                                                   "ownership_verified": True, "parent_pid": 111}])
        platform["open"] = protocol["open"] = {"startup": trace}
        save()
        data = self.status()
        self.assertEqual((data["result"], data["one_c_started"], data["platform_checked"]), ("blocked", True, False))
        for changes in ({"run_id": "foreign"}, {"events": [{"stage": "debugger_created", "pid": 112}]}):
            with self.subTest(keys=list(changes)):
                atomic_json(path, dict(previous, **changes))
                self.status(code="invalid_report")

    def test_launcher_copy_requires_both_base_list_snapshots(self):
        report, platform, protocol, save = self.launcher_records()
        snapshots = protocol["base_list"]
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        for missing in ("before", "after", "unchanged", "base_list"):
            with self.subTest(missing=missing):
                for row in (platform, protocol):
                    if missing == "base_list":
                        row.pop("base_list")
                    else:
                        row["base_list"] = {k: v for k, v in snapshots.items() if k != missing}
                save()
                data = self.status()
                self.assertEqual((data["tests"], data["cleanup"]["status"]), ("passed", "unknown"))
                self.assertIs(data["cleanup"]["cleanup_verified"], True)
        self.assertEqual(self.status(), self.independent())
        platform["base_list"] = protocol["base_list"] = snapshots
        snapshots["after"]["values"] += 1
        save()
        self.status(code="invalid_report")
        snapshots["unchanged"] = False
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "failed")
        snapshots.update(before={"root": TITLES, "present": False}, after={"root": TITLES, "present": False},
                         unchanged=True)
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")

    @unittest.skipUnless(os.name == "nt", "Windows directory enumeration")
    def test_directory_end_uses_error_saved_at_the_windows_call(self):
        self.configuration_profile()
        self.execute()
        # The OS last-error slot can change before Python regains the GIL.
        # A delayed read of that slot must not turn EOF into input_changed.
        with patch.object(run_status77.ctypes, "GetLastError", return_value=0):
            self.assertEqual(self.status()["freshness"], "inputs_match")
        with (patch.object(run_status77, "_directory_info", return_value=False),
              patch.object(run_status77.ctypes, "get_last_error", return_value=5)):
            self.status(code="input_changed")

    def test_launcher_foreign_registry_snapshots_do_not_verify_cleanup(self):
        report, platform, protocol, save = self.launcher_records()
        for present in (True, False):
            with self.subTest(present=present):
                for key in ("before", "after"):
                    row = protocol["base_list"][key]
                    if not present:
                        row.clear()
                    row.update(root=TITLES + "\\" + SECRET, present=present)
                save()
                data = self.status()
                self.assertEqual((data["tests"], data["cleanup"]["status"]), ("passed", "unknown"))
        self.assertEqual(data, self.independent())

    def test_launcher_timeout_windows_and_stop_channels(self):
        report, platform, protocol, save = self.launcher_records()
        opening = protocol["open"]
        for row, key, value in (
                (opening, "timeout_windows", {"run_id": ID, "windows": [{"title": SECRET}]}),
                (opening, "timeout_windows", {"run_id": ID, "error": SECRET}),
                (opening["startup"], "error", SECRET),
                (protocol, "marker_read_failure", {"error": SECRET}),
                (protocol, "initialize_permit_error", SECRET),
                (platform, "reason", "open_timeout"), (report, "reason", "shutdown_timeout")):
            with self.subTest(key=key, value=value):
                previous = dict(row)
                row[key] = value
                save()
                row.clear()
                row.update(previous)
                data = self.status(code="invalid_report")
                self.assertEqual(data["cleanup"]["status"], "unknown")
                self.assertIsNone(data["timed_out"])
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_launcher_timeout_snapshot_requires_owned_open_timeout(self):
        report, platform, protocol, save = self.blocked_records()
        opening = platform["open"] = protocol["open"] = {}
        for row in (report, platform, protocol):
            row.update(reason="open_timeout", timeout_phase="open")
        protocol["native_timeout_phase"] = "open"
        for evidence in ({"windows": []}, {"error": SECRET}):
            opening["timeout_windows"] = dict(evidence, run_id=ID)
            save()
            data = self.status()
            self.assertEqual((data["result"], data["timed_out"], data["timeout_phase"]), ("blocked", True, "open"))
        for evidence in ({"run_id": "other", "windows": []}, {"windows": []}, None):
            with self.subTest(evidence=evidence):
                opening["timeout_windows"] = evidence
                save()
                self.status(code="invalid_report")
        opening["timeout_windows"] = {"run_id": ID, "windows": []}
        for row in (report, platform, protocol):
            row.update(reason="calculation_timeout", timeout_phase="calculation")
        protocol["native_timeout_phase"] = "ert-operation"
        save()
        self.status(code="invalid_report")

    def test_launcher_separate_timeout_file_and_shutdown_phase(self):
        report, platform, protocol, save = self.blocked_records()
        path = self.folder / "native" / "open-timeout-windows.json"
        path.parent.mkdir()
        snapshot = {"run_id": ID, "windows": [{"title": SECRET}]}
        atomic_json(path, snapshot)
        opening = protocol["open"] = platform["open"] = {"timeout_windows": snapshot}
        for row in (report, platform, protocol):
            row.update(timeout_phase="open", reason="open_timeout")
        shutdown = report["shutdown"]
        shutdown.update(status="blocked", issues=["timeout_phase: open"])
        save()
        self.assertTrue(self.status()["timed_out"])
        shutdown["issues"] = ["timeout_phase: session"]
        save()
        self.status(code="invalid_report")
        shutdown["issues"] = ["timeout_phase: open"]
        opening["timeout_windows"] = dict(snapshot, windows=[])
        save()
        self.status(code="invalid_report")
        del opening["timeout_windows"]
        for row in (report, platform, protocol):
            row.update(timeout_phase=None, reason=None)
        shutdown["issues"] = []
        save()
        self.status(code="invalid_report")

    def test_launcher_registration_overrun_before_start_is_blocked(self):
        report, platform, protocol, save = self.blocked_records()
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        for row in (report, platform, protocol):
            row.update(reason="open_timeout", timeout_phase="open")
        platform["open"] = protocol["open"] = {
            "startup_deadline_s": 30, "registration_wait": {"acquired": True, "elapsed_s": 30.001},
            "startup": {"schema_version": 1, "run_id": ID, "status": "blocked", "events": []}}
        report["shutdown"].update(status="blocked", server_exit_code=None)
        save()
        data = self.status()
        self.assertEqual((data["result"], data["timed_out"], data["one_c_started"]), ("blocked", True, None))
        protocol["open"]["registration_wait"]["acquired"] = False
        save()
        self.assertIs(self.status()["one_c_started"], False)

    def test_launcher_deadlines_also_bind_startup_and_shutdown(self):
        report, platform, protocol, save = self.launcher_records()
        opening = protocol["open"]
        times = opening["startup_s"] = {"ownership": 2, "debugger_ready": 3}
        durations = platform["phase_durations_s"] = protocol["phase_durations_s"] = {
            "session": 100, "shutdown": 20}
        save()
        self.assertEqual(self.status()["result"], "passed")
        for row, key, value in ((times, "debugger_ready", 30.001), (durations, "shutdown", 20.001),
                                (durations, "session", 2), (opening, "registration_wait", None)):
            with self.subTest(key=key):
                previous = row[key]
                row[key] = value
                save()
                row[key] = previous
                self.status(code="invalid_report")
        legacy_report(report)
        del opening["registration_wait"], report["comparison"]
        save()
        self.assertEqual(self.status()["freshness"], "unknown")

    def test_launcher_sequential_intervals_and_rounding(self):
        report, platform, protocol, save = self.launcher_records()
        opening = protocol["open"]
        opening["startup_s"] = dict(ownership=2, debugger_ready=2.5)
        durations = protocol["phase_durations_s"] = platform["phase_durations_s"] = dict(shutdown=4)
        # Registration, ownership and readiness are nested. Shutdown follows them.
        for session in (6.5, 6.499, 7):
            with self.subTest(session=session):
                durations["session"] = session
                save()
                self.assertTrue(self.status()["platform_checked"])
        for session in (4, 6.498):
            with self.subTest(session=session):
                durations["session"] = session
                save()
                self.status(code="invalid_report")
        del opening["startup_s"]
        durations["session"] = 4
        save()
        self.status(code="invalid_report")  # registration itself already took 1 second
        del opening["registration_wait"]
        save()
        self.assertTrue(self.status()["platform_checked"])
        durations.update(session=2.5, shutdown=None)
        opening["startup_s"] = dict(debugger_ready=2.5)
        save()
        self.assertTrue(self.status()["platform_checked"])

    def test_launcher_sequential_intervals_with_only_stage_durations(self):
        report, platform, protocol, save = self.launcher_records()
        protocol["open"]["startup_s"] = dict(debugger_ready=2.5)
        durations = platform["phase_durations_s"] = dict(session=6.5, shutdown=4)
        save()
        self.assertTrue(self.status()["platform_checked"])
        durations["session"] = 4
        save()
        self.status(code="invalid_report")

    def test_startup_proof_interleaves_milliseconds_and_trace_events(self):
        _, platform, protocol, save = self.launcher_records()
        opening = protocol["open"]
        times = opening["startup_s"] = dict(ownership=2, debugger_ready=2.5)
        platform["phase_durations_s"] = protocol["phase_durations_s"] = dict(session=12, shutdown=1)
        trace = opening["startup"]
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        for created, owned, commands, valid in (
                (1.9, 2.1, 2.6, True), (2.0005, 2.4995, 2.4995, True),
                (6, 7, 8, False), (2.000501, 2.1, 3, False), (1.5, 1.999499, 3, False),
                (1.5, 2.500501, 3, False), (1.5, 2.1, 2.499499, False)):
            with self.subTest(created=created, owned=owned, commands=commands):
                trace["events"] = [dict(stage="debugger_created", observed_s=created),
                                   dict(stage="server_owned", pid=123, ownership_verified=True, observed_s=owned),
                                   dict(stage="debugger_commands", observed_s=commands)]
                atomic_json(path, trace)
                save()
                if valid:
                    self.assertTrue(self.status()["platform_checked"])
                else:
                    self.status(code="invalid_report")
        del times["ownership"]
        trace["events"] = [dict(stage="debugger_created", observed_s=6)]
        atomic_json(path, trace)
        save()
        self.status(code="invalid_report")

    def test_launcher_registration_wait_boundary_and_contention(self):
        report, platform, protocol, save = self.launcher_records()
        opening = platform["open"]
        wait = opening["registration_wait"]
        for elapsed in (29.999, 30.0):
            wait.update(elapsed_s=elapsed, contended=True, contention_elapsed_s=29)
            save()
            self.assertEqual(self.status()["result"], "passed")
        for key, value in (("elapsed_s", 31), ("elapsed_s", 30.001), ("elapsed_s", -1),
                           ("elapsed_s", True), ("elapsed_s", None), ("acquired", 1),
                           ("contention_elapsed_s", 30.001), ("contended", False)):
            with self.subTest(key=key, value=value):
                original = wait[key]
                wait[key] = value
                save()
                wait[key] = original
                self.status(code="invalid_report")
        wait.update(elapsed_s=1, contention_elapsed_s=0)
        opening["startup_s"] = {"ownership": 0.5, "debugger_ready": 2}
        save()
        self.status(code="invalid_report")

    def test_launcher_registration_uses_reduced_budget_without_reindex(self):
        report, platform, protocol, save = self.launcher_records()
        report["comparison"]["wait_for_copy"] = True
        target = history_inputs77.copy_path_tag(self.root / "excluded-copy")
        platform["base_copy"]["wait"] = dict(acquired=True, elapsed_s=5, contended=True, target=target)
        effective = report["platform"]["deadlines_effective"]
        report["deadlines"].update(reindex_timeout_s=10.0, phase_sum_s=130.0)
        report["deadlines"]["sources"]["reindex"] = effective["sources"]["reindex"] = "cli"
        effective.update(open_timeout_s=25.0001, total_timeout_s=195.0001, reindex_timeout_s=10.0,
                         phase_sum_s=125.0001)
        opening = protocol["open"]
        opening.update(startup_deadline_s=25.0001, deadline_s=35.0001, reindex_expected=True)
        wait = opening["registration_wait"]
        wait.update(elapsed_s=25.0)
        save()
        self.assertEqual(self.status()["result"], "passed")
        for row, key, value in ((wait, "elapsed_s", 25.001), (opening, "startup_deadline_s", 35.0001),
                                (effective, "total_timeout_s", 200), (opening, "deadline_s", 40)):
            with self.subTest(key=key):
                original = row[key]
                row[key] = value
                save()
                row[key] = original
                self.status(code="invalid_report")
        protocol["platform_identity"]["deadlines_effective"] = deepcopy(report["deadlines"])
        save()
        self.status(code="invalid_report")
        # Even consistent copies cannot give the registration back the time spent in the copy queue.
        report["platform"]["deadlines_effective"] = protocol["platform_identity"]["deadlines_effective"]
        opening.update(startup_deadline_s=30, deadline_s=40)
        save()
        self.status(code="invalid_report")

    def test_launcher_budget_matches_unchanged_project_except_cli_overrides(self):
        report, platform, protocol, save = self.launcher_records()
        for deadlines in (report["deadlines"], report["platform"]["deadlines_effective"]):
            deadlines.update(open_timeout_s=40.0, phase_sum_s=130.0)
        platform["open"].update(deadline_s=40.0, startup_deadline_s=40.0)
        platform["open"]["registration_wait"]["elapsed_s"] = 31
        save()
        self.status(code="invalid_report")
        report["deadlines"]["sources"]["open"] = "cli"
        save()
        self.status(code="invalid_report")
        for deadlines in (report["deadlines"], report["platform"]["deadlines_effective"]):
            deadlines["sources"]["open"] = "cli"
        save()
        self.assertEqual(self.status()["result"], "passed")
        platform["open"]["startup"]["events"] = [{"stage": "registration_acquired", "observed_s": 29}]
        save()
        self.status(code="invalid_report")

    def test_launcher_deadline_sources_bind_all_effective_budgets(self):
        report, platform, protocol, save = self.launcher_records()
        deadlines = report["deadlines"]
        effective = protocol["platform_identity"]["deadlines_effective"]
        for phase in deadlines["sources"]:
            with self.subTest(phase=phase):
                old = effective["sources"][phase]
                effective["sources"][phase] = "cli"
                save()
                effective["sources"][phase] = old
                self.status(code="invalid_report")
        del deadlines["sources"]["open"], effective["sources"]["open"]
        save()
        self.status(code="invalid_report")
        for sources in (deadlines["sources"], effective["sources"]):
            sources["open"] = "invented"
        save()
        self.status(code="invalid_report")

    def test_launcher_startup_event_deadlines_before_activation(self):
        report, platform, protocol, save = self.launcher_records()
        opening = platform["open"]
        stages = ("registration_acquired", "debugger_created", "server_owned", "debugger_commands",
                  "observer_bound", "factory_observed", "activation_ready", "client_created")
        events = opening["startup"]["events"] = [dict(stage=s, observed_s=i + 1) for i, s in enumerate(stages)]
        events[2].update(pid=123, ownership_verified=True)
        save()
        self.assertEqual(self.status()["result"], "passed")
        for i, stage in enumerate(stages[:6]):
            with self.subTest(stage=stage):
                for event in events[i:]:
                    event["observed_s"] = 30.0
                save()
                self.assertEqual(self.status()["result"], "passed")
                for event in events[i:]:
                    event["observed_s"] = 30.000001
                save()
                self.status(code="invalid_report")
                for j, event in enumerate(events):
                    event["observed_s"] = j + 1
        events[4]["observed_s"] = 0.5
        save()
        self.status(code="invalid_report")
        # Once activation is ready, opening may use the reindex allowance.
        for deadlines in (report["deadlines"], report["platform"]["deadlines_effective"]):
            deadlines.update(reindex_timeout_s=10.0, phase_sum_s=130.0)
            deadlines["sources"]["reindex"] = "cli"
        opening.update(deadline_s=40.0, reindex_expected=True)
        events[4]["observed_s"] = 5
        events[-1]["observed_s"] = 31
        save()
        self.assertEqual(self.status()["result"], "passed")
        for event in events[4:]:
            event["observed_s"] = 31
        save()
        self.status(code="invalid_report")

    def test_launcher_client_and_proxy_use_the_full_open_deadline(self):
        report, platform, protocol, save = self.launcher_records()
        opening = platform["open"]
        events = opening["startup"]["events"] = [
            dict(stage="server_owned", pid=123, ownership_verified=True, observed_s=2),
            dict(stage="activation_ready", observed_s=3), dict(stage="client_created", observed_s=4),
            dict(stage="proxy_verified", pid=123, observed_s=5)]
        for extra in (0, 10):
            for limits in (report["deadlines"], report["platform"]["deadlines_effective"]):
                limits.update(reindex_timeout_s=extra, phase_sum_s=120 + extra)
                limits["sources"]["reindex"] = "cli" if extra else "absent"
            limit = 30 + extra
            opening.update(deadline_s=limit, reindex_expected=bool(extra))
            for index in (2, 3):
                with self.subTest(extra=extra, stage=events[index]["stage"]):
                    events[2]["observed_s"] = 4
                    for event in events[index:]:
                        event["observed_s"] = limit
                    save()
                    self.assertEqual(self.status()["result"], "passed")
                    for event in events[index:]:
                        event["observed_s"] = limit + 1
                    save()
                    self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_launcher_initialize_events_obey_total_deadline_after_copy_wait(self):
        report, platform, protocol, save = self.launcher_records()
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        trace = protocol["open"]["startup"]
        platform["phase_durations_s"] = protocol["phase_durations_s"] = {"session": 205}
        for wait in (0, 5):
            if wait:
                report["comparison"]["wait_for_copy"] = True
                target = history_inputs77.copy_path_tag(self.root / "excluded-copy")
                platform["base_copy"]["wait"] = dict(acquired=True, elapsed_s=wait, target=target)
                report["platform"]["deadlines_effective"].update(open_timeout_s=25, total_timeout_s=195)
                protocol["open"].update(deadline_s=25, startup_deadline_s=25)
            limit = 200 - wait
            for stage in ("initialize_permitted", "initialize_started", "initialize_finished"):
                with self.subTest(stage=stage, wait=wait):
                    trace["events"] = [dict(stage=stage, observed_s=limit)]
                    save()
                    atomic_json(path, trace)
                    self.assertEqual(self.status()["result"], "passed")
                    trace["events"][0]["observed_s"] = limit + 0.000001
                    save()
                    atomic_json(path, trace)
                    self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_launcher_check_is_the_load_and_precedes_application_commands(self):
        report, platform, protocol, save = self.launcher_records()
        check, execute = protocol["operations"]
        for ops in ([dict(check, status="failed"), execute], [dict(check, status="blocked"), execute],
                    [dict(check, diagnostics=[{"message": SECRET}]), execute], [execute, check], [execute]):
            with self.subTest(ops=ops):
                protocol["operations"] = ops
                save()
                self.status(code="invalid_report")
        protocol["operations"] = [dict(check, status="failed"), execute]
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        protocol["load"]["status"] = "failed"
        report.update(status="failed", exit_code=1)
        platform["status"] = protocol["status"] = "failed"
        report["stages"][-1].pop("tests")
        report["stages"][-1]["status"] = "skipped"
        save()
        data = self.status()
        self.assertEqual((data["result"], data["platform_checked"], data["tests"]), ("failed", True, "skipped"))

    def test_launcher_custom_adapter_allows_expected_application_failure(self):
        write_project(self.root, project_id=SECRET, tests=(("control-42", "failed"),))
        scenario = base_scenario(operations=[{"name": "control-42", "status": "failed", "value": SECRET}])
        report, protocol, save = self.native_records(scenario)
        protocol["operations"].insert(0, {"name": "check", "status": "passed", "diagnostics": []})
        save()
        self.assertEqual(self.status()["tests"], "passed")
        legacy_report(report)
        del report["comparison"]
        save()
        self.assertEqual(self.status()["freshness"], "unknown")
        protocol["operations"][0]["status"] = "failed"
        save()
        self.status(code="invalid_report")

    def test_resume_external_open_and_result_are_application_commands(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "failed"), ("result", "passed")))
        ops = [dict(name="open", status="failed", value=SECRET), dict(name="result", status="passed")]
        report, protocol, save = self.native_records(base_scenario(operations=ops))
        for version in ("current", "legacy", "without_comparison"):
            with self.subTest(version=version):
                if version == "legacy":
                    legacy_report(report)
                elif version == "without_comparison":
                    del report["comparison"]
                for explicit_null in (False, True):
                    with self.subTest(explicit_null=explicit_null):
                        if explicit_null:
                            protocol["native_timeout_phase"] = None
                        else:
                            protocol.pop("native_timeout_phase", None)
                        save()
                        self.start()
                        data = self.status()
                        self.assertEqual((data["result"], data["tests"], data["platform_checked"]),
                                         ("passed", "passed", True))
                        if version == "without_comparison":
                            self.assertEqual(data["freshness"], "unknown")
                            self.assertEqual(data, self.independent())
        # Actual form evidence still requires a check operation, even in an old report.
        protocol["operations"][0]["form"] = dict(found=True)
        save()
        self.status(code="invalid_report")

    def test_launcher_adapter_is_saved_even_when_stand_changes(self):
        report, platform, protocol, save = self.launcher_records()
        self.stand.write_text(self.stand.read_text(encoding="utf-8").replace('runtime="headless"', 'launcher="fake"'),
                              encoding="utf-8")
        self.assertEqual(self.status()["freshness"], "stale")
        protocol["operations"].pop(0)
        save()
        self.status(code="invalid_report")

    def test_launcher_forms_expected_failure_keeps_successful_load(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "failed"),))
        ops = [{"name": name, "status": status, "diagnostics": []}
               for name, status in (("check", "passed"), ("open", "failed"), ("result", "passed"))]
        ops[0]["value"] = "1"
        ops[1]["value"] = "0"
        report, protocol, save = self.native_records(base_scenario(operations=ops),
                                                     configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        protocol["operations"][0]["status"] = "failed"
        save()
        self.status(code="invalid_report")
        protocol["operations"][0]["status"] = "passed"
        protocol["reason"] = "compilation_failed"
        save()
        self.status(code="invalid_report")

    def test_launcher_forms_required_commands_and_values(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "passed"),))
        check, opened, result = ops = [dict(name=name, status="passed", diagnostics=[], value="1")
                                       for name in ("check", "open", "result")]
        report, protocol, save = self.native_records(base_scenario(operations=ops),
                                                    configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        for commands in ([check, opened], [check, result], [check, result, opened],
                         [check, opened, dict(result, status="blocked")],
                         [dict(check, value="0"), opened, result], [dict(check, value=1), opened, result],
                         [dict(check, value=None), opened, result], [check, dict(opened, value="0"), result],
                         [check, opened, dict(result, form_issues=[SECRET])]):
            with self.subTest(commands=commands):
                protocol["operations"] = commands
                save()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_forms_open_window_evidence(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "passed"),))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        opened = ops[1]
        opened.update(form_issues=[], form=dict(found=True, units=dict(consistent=True)))
        _, _, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        for form in (dict(found=False), dict(found=True, units=dict(consistent=False)), dict(found=True, error=SECRET)):
            with self.subTest(form=form):
                opened["form"] = form
                save()
                self.status(code="invalid_report")

    def link_window(self, report, protocol, save, window, *, extra=()):
        """Bind the same inspection in all three inventories, like the forms adapter."""
        path = self.folder / "form" / "form-window.json"
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, {"run_id": ID, **window})
        items = [file_evidence(p, root=self.folder, complete=True) for p in (*extra, path)]
        report["result_files"] = report["stages"][-2]["result_files"] = items
        protocol["result_files"] = [dict(path=item["path"], size=item["size_bytes"],
                                         sha256=item["sha256"], complete=True) for item in items]
        save()

    def test_resume_linked_window_must_support_open(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "passed"),))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        form = dict(found=True, units=dict(consistent=True), parent=SECRET)
        ops[1].update(form=form, form_issues=[])
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")

        def publish(**changes):
            self.link_window(report, protocol, save, form | changes)

        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            for change in (dict(found=False), dict(error=SECRET), dict(units=dict(consistent=False)),
                           dict(run_id="foreign"), dict(parent="different")):
                with self.subTest(legacy=legacy, field=next(iter(change))):
                    publish(**change)
                    data = self.status(code="invalid_report")
                    self.assertIsNone(data["tests"])
                    self.assertIsNone(data["platform_checked"])
            publish(found=False)
            with self.subTest(legacy=legacy, process=True):
                self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        del ops[1]["form"]
        publish(found=False)
        self.status(code="invalid_report")

    def test_resume_linked_window_steps_match_result(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "passed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{value="Name",text="42"}]\n')
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[], value="42")
        step = dict(index=1, kind="value", target="Name", status="passed", issue=None, round_trip=trip)
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        ops.append(dict(name="result", status="passed", diagnostics=[], steps=[step], form_issues=[]))
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.link_window(report, protocol, save, dict(found=True, steps=[step]))
        self.assert_read_only()
        for change in (dict(found=False, steps=[step]), dict(found=True, steps=[]),
                       dict(found=True, steps=[dict(step, round_trip=dict(trip, value=SECRET))])):
            with self.subTest(found=change["found"], steps=len(change["steps"])):
                self.link_window(report, protocol, save, change)
                self.status(code="invalid_report")

    def test_open_checks_saved_geometry_measurements(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "passed"),))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        form = dict(found=True)
        ops[1].update(form=form, form_issues=[])
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.start()

        def publish(**fields):
            form["units"] = dict(consistent=True, tolerance_px=2, **fields)
            self.link_window(report, protocol, save, dict(form, controls=[dict(id=4152), dict(id=4153)]))

        publish(max_residual_px=2.0, residuals_px={"4152": 0.25, "4153": 2.0})
        self.assertEqual(self.status()["tests"], "passed")
        for fields in (dict(max_residual_px=7, residuals_px={"4152": 1, "4153": 7}),
                       dict(max_residual_px=2.01), dict(residuals_px={"4152": 7}),
                       dict(max_residual_px=0, residuals_px={"4152": 1}),
                       dict(max_residual_px=True), dict(residuals_px={"4153": -1})):
            with self.subTest(fields=fields):
                publish(**fields)
                self.status(code="invalid_report")
        legacy_report(report)
        del report["comparison"]
        publish(max_residual_px=7, residuals_px={"4152": 7})
        self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def check_open_failure_with_successful_steps(self, expectation):
        write_project(self.root, project_id=SECRET, tests=(("open", expectation), ("result", "passed")))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{value="Name",text="42"}]\n')
        record = dict(index=1, kind="value", target="Name", status="passed", issue=None, form_open=True,
                      round_trip=dict(returned=True, complete=True, diagnostics=[], value="42"))
        opened = dict(name="open", status="failed", value=None, diagnostics=[dict(line=1, message=SECRET)],
                      form_issues=["1C reported an error: line 1: " + SECRET])
        ops = [dict(name="check", status="passed", diagnostics=[], value="1"), opened,
               dict(name="result", status="passed", diagnostics=[], value=None, steps=[record], form_issues=[])]
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        row, outcome = report["stages"][-1]["tests"]
        self.assertTrue(outcome["expectation_met"])
        expected = "passed" if expectation == "failed" else "failed"
        self.assertEqual(report["stages"][-1]["status"], expected)
        window = dict(found=True, steps=[record])
        self.start()

        def publish():
            self.link_window(report, protocol, save, window)

        # A diagnostic does not turn a layout claim into a controller error.
        with (self.subTest(case="contradictory layout"),
              patch.dict(opened, form_issues=["controls missing: 4152"]),
              patch.dict(window, controls=[dict(id=4152)])):
            publish()
            self.status(code="invalid_report")
        for case in ("null", "omitted", "layout"):
            with self.subTest(case=case):
                if case == "omitted":
                    opened.pop("value")
                elif case == "layout":
                    opened["diagnostics"] = row["diagnostics"] = []
                    opened["value"] = row["value"] = "1"
                    opened["form_issues"] = ["positions do not follow one mapping: max residual 7"]
                    window["units"] = dict(consistent=False, tolerance_px=2, max_residual_px=7,
                                           residuals_px={"4152": 7})
                    opened["form"] = dict(found=True, units=window["units"])
                publish()
                status = self.status()
                self.assertEqual((status["result"], status["tests"], status["freshness"]),
                                 (expected, expected, "inputs_match"))
                self.assertEqual(self.independent(), status)
        with patch.dict(window, error=SECRET):
            publish()
            self.status(code="invalid_report")
        window["units"].update(max_residual_px=2, residuals_px={"4152": 2})
        opened["form_issues"] = ["positions do not follow one mapping: max residual 2"]
        publish()
        self.status(code="invalid_report")

    def test_expected_open_failure_keeps_successful_steps(self):
        self.check_open_failure_with_successful_steps("failed")

    def test_unexpected_open_failure_keeps_successful_steps(self):
        self.check_open_failure_with_successful_steps("passed")

    def test_open_geometry_does_not_invalidate_successful_actions(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "failed"), ("result", "passed")))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nclick_id=42\n')
        form = dict(found=True, units=dict(consistent=False, reason="no common controls", controls=0))
        click = dict(record_id=42, found=True, returned=True, button=dict(inside_client=True))
        ops = [dict(name="check", status="passed", diagnostics=[], value="1"),
               dict(name="open", status="failed", diagnostics=[], value="1", form=form,
                    form_issues=["positions do not follow one mapping: max residual no common controls"]),
               dict(name="result", status="passed", value="clicked:1", diagnostics=[], click=click)]
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.link_window(report, protocol, save, dict(form, click=click))
        self.assertEqual(self.status()["tests"], "passed")
        click["returned"] = False
        self.link_window(report, protocol, save, dict(form, click=click))
        self.status(code="invalid_report")

    def test_resume_linked_window_older_click(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "passed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nclick_id=42\n')
        click = dict(record_id=42, found=True, returned=True, button=dict(inside_client=True))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        ops.append(dict(name="result", status="passed", value="clicked:1", diagnostics=[], click=click))
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        legacy_report(report)
        self.link_window(report, protocol, save, dict(found=True, click=click))
        self.assertEqual(self.status()["tests"], "passed")
        self.link_window(report, protocol, save, dict(found=True, click=dict(click, returned=False)))
        self.status(code="invalid_report")

    def form_step_records(self, *, failed=False):
        expected = "failed" if failed else "passed"
        write_project(self.root, project_id=SECRET, tests=(("result", expected),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{message="synthetic"}]\n')
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        step = dict(index=1, kind="message", target="synthetic", status=expected, issue=SECRET if failed else None,
                    round_trip=dict(returned=True, complete=True, diagnostics=[], messages=[] if failed else ["synthetic"]))
        ops.append(dict(name="result", status=expected, diagnostics=[], value=None, steps=[step],
                        form_issues=[SECRET] if failed else []))
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        return report["stages"][-1]["tests"][0], protocol["operations"], save

    def test_forms_result_requires_all_successful_declared_steps(self):
        row, ops, save = self.form_step_records()
        result = ops[-1]
        step, = result["steps"]
        for records in ([], None, [step, step], [{}], [dict(step, issue=SECRET)], [dict(step, status="failed")],
                        [dict(step, index=True)], [dict(step, kind="click")], [dict(step, target=SECRET)],
                        [dict(step, round_trip=dict(step["round_trip"], diagnostics=[{"message": SECRET}]))]):
            with self.subTest(records=records):
                if records is None:
                    result.pop("steps")
                else:
                    result["steps"] = records
                save()
                self.status(code="invalid_report")
        result["steps"] = [step]
        for op in ops[1:]:
            with self.subTest(command=op["name"]):
                op["diagnostics"] = [{"message": SECRET}]
                if op is result:
                    row["diagnostics"] = op["diagnostics"]
                save()
                op["diagnostics"] = []
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_forms_failed_step_can_meet_negative_expectation(self):
        self.form_step_records(failed=True)
        self.assertEqual(self.independent()["result"], "passed")

    def check_failed_message(self, kind):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{click="Start"},{' + kind + '="Ready"}]\n')
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        first = dict(index=1, kind="click", target="Start", status="passed", issue=None,
                     action=dict(returned=True), round_trip=deepcopy(trip))
        issue = ("step 2 (" + kind + " 'Ready'): "
                 + ("no such message among []" if kind == "message" else "the message is there"))
        last = dict(index=2, kind=kind, target="Ready", status="failed", issue=issue, round_trip=trip)
        steps = [first, last]
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        result = dict(name="result", status="failed", diagnostics=[], value=None, steps=steps, form_issues=[issue])
        report, protocol, save = self.native_records(base_scenario(operations=ops + [result]),
                                                     configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        self.start()
        for source in (None, first, last):
            with self.subTest(source=source and source["index"]):
                for step in steps:
                    step["round_trip"]["messages"] = ["  Ready "] if step is source else []
                self.link_window(report, protocol, save, dict(found=True, steps=steps))
                if (source is None) == (kind == "message"):
                    self.assertEqual(self.status()["tests"], "passed")
                else:
                    self.status(code="invalid_report")
        last["issue"] = result["form_issues"][0] = "step 2: the step's messages were not saved completely"
        trip.update(complete=False)
        self.link_window(report, protocol, save, dict(found=True, steps=steps))
        self.assertEqual(self.status()["tests"], "passed")
        last["issue"] = result["form_issues"][0] = "step 2: RuntimeError: " + SECRET
        del last["round_trip"]
        self.link_window(report, protocol, save, dict(found=True, steps=steps))
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_stop_failed_message(self):
        self.check_failed_message("message")

    def test_resume_stop_failed_no_message(self):
        self.check_failed_message("no_message")

    def expected_form_failure(self, command, *, parameters=""):
        write_project(self.root, project_id=SECRET, tests=((command, "failed"),))
        if parameters:
            with self.project.open("a", encoding="utf-8") as stream:
                stream.write(f"[platform.parameters]\n{parameters}\n")
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        op, = [item for item in ops if item["name"] == command]
        op.update(status="failed", form_issues=[])
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        self.start()

        def publish(window, *extra):
            self.link_window(report, protocol, save, window, extra=extra)

        return report, op, publish

    def linked_action_result(self, parameters, result, window, description, steps=None, *,
                             expectation="passed", created=None):
        """Judge the operation once, then publish matching copies with fresh file evidence."""
        write_project(self.root, project_id=SECRET, tests=(("result", expectation),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write(f"[platform.parameters]\n{parameters}\n")
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        ops.append(result)
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        expected = "passed" if result["status"] == expectation else "failed"
        self.assertEqual(report["stages"][-1]["status"], expected)
        directory = self.folder / "form"
        directory.mkdir(exist_ok=True)
        self.start()

        def publish(*snapshots):
            extra = list(snapshots)
            for name, data in (("description", description), ("steps", steps), ("created-description", created)):
                if data is not None:
                    path = directory / (name + ".json")
                    atomic_json(path, data)
                    extra.append(path)
            self.link_window(report, protocol, save, window, extra=extra)

        return publish

    def check_action_failure(self, step, action, reason, *, closes=False):
        kind, target = step["kind"], step["target"]
        parameters = f'steps=[{{{kind}="{target}"'
        if "text" in step:
            parameters += f',text="{step["text"]}"'
        if closes:
            step["closes"] = True
            parameters += ",closes=true"
        controls = [] if kind == "key" else [{"id": step["record_id"], "identifier": target,
                                               "class": step["element_class"]}]
        description = dict(controls=controls, browser=dict(position=0, columns=0))
        call = dict(returned=True, complete=True, diagnostics=[], messages=[])
        record = dict(step, status="failed", form_open=not closes, action=action)
        result = dict(name="result", status="failed", diagnostics=[], value=None, steps=[record])
        window = dict(found=True, steps=[record], controls=[dict(id=4151 if kind == "key" else 4152)])
        publish = self.linked_action_result(parameters + "}]", result, window, description, [step],
                                            expectation="failed")

        def save(issue, **reply):
            record["issue"] = f"step 1 ({kind} {target!r}): {issue}"
            result["form_issues"] = [record["issue"]]
            if action.get("returned"):
                record["calls"] = [dict(call, **reply)]
                record["round_trip"] = dict(call, calls=1, **reply)
            else:
                record.pop("calls", None)
                record.pop("round_trip", None)
            publish()

        for issue, reply in (("the step's messages were not saved completely", dict(complete=False)),
                             ("1C did not answer after the step: no answer", dict(returned=False)),
                             ("1C reported an error: line 1: " + SECRET, dict(diagnostics=[dict(line=1, message=SECRET)]))):
            with self.subTest(issue=issue):
                save(issue, **reply)
                self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(record, form_open=closes):
            save("the form did not close" if closes else "the form closed")
            self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(action, clear=True, refused=SECRET):
            save(SECRET)
            self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(action, clear=True, returned=False):
            save("the message did not return")
            self.assertEqual(self.status()["tests"], "passed")
        if kind == "select":
            with patch.dict(action, selection_verified=False, after=action["before"]):
                save(reason)
                self.assertEqual(self.status()["tests"], "passed")
            with patch.dict(action, selection_verified=False, after=dict(items=["a", "b"], index=-1, text=None)):
                save(reason)
                self.assertEqual(self.status()["tests"], "passed")
            with patch.dict(action):
                del action["selection_verified"], action["after"]
                save(reason)
                self.assertEqual(self.status()["tests"], "passed")
            with self.subTest(case="flag contradicts readback"), patch.dict(action, selection_verified=False):
                save(reason)
                self.status(code="invalid_report")
            with (self.subTest(case="selected text contradicts its list"), patch.dict(action, selection_verified=False),
                  patch.dict(action["after"], text="a")):
                save(reason)
                self.status(code="invalid_report")
        with self.subTest(case="complete call, truncated summary"):
            save("the step's messages were not saved completely", complete=False)
            record["calls"][0]["complete"] = True
            publish()
            self.status(code="invalid_report")
        with self.subTest(case="complete successful action"):
            save(reason)
            self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def test_form_action_failed_input(self):
        step = dict(index=1, kind="input", target="Name", text="Ada", record_id=31, element_class="1CEDIT")
        self.check_action_failure(step, dict(returned=True, requested=True, found=True, text="Ada", characters_sent=3),
                                  "the form closed")

    def test_form_action_failed_select(self):
        step = dict(index=1, kind="select", target="List", text="b", record_id=32, element_class="COMBOBOX")
        action = dict(returned=True, requested=True, combo=True, text="b", selected_index=1, notification_sent=True,
                      before=dict(items=["a", "b"], index=0, text="a"),
                      after=dict(items=["a", "b"], index=1, text="b"), selection_verified=True)
        self.check_action_failure(step, action, "COMBOBOX selection was not verified")

    def test_form_action_failed_key(self):
        self.check_action_failure(dict(index=1, kind="key", target="Down"),
                                  dict(returned=True, key="Down", posted=True, vk=40), "the form closed")

    def test_form_action_failed_key_with_closes(self):
        self.check_action_failure(dict(index=1, kind="key", target="Escape"),
                                  dict(returned=True, key="Escape", posted=True, vk=27),
                                  "the form did not close", closes=True)

    def button_form(self):
        description = {"controls": [
            {"id": 42, "identifier": "Start", "class": "BUTTON", "caption": "&Run"},
            {"id": 43, "identifier": "Stop", "class": "BUTTON", "caption": "&Start"}]}
        controls = [{"id": 4153 - i, "hwnd": 100 + i, "class": "Button", "text": item["caption"],
                     "inside_client": True, "enabled": True, "visible": True, "rect": [20 * i, 0, 20, 10]}
                    for i, item in enumerate(description["controls"])]
        clicks = [dict(control_id=c["id"], button={k: v for k, v in c.items() if k != "id"},
                       message="BM_CLICK", found=True, requested=True, returned=True, identity_rechecked=True)
                  for c in controls]
        return description, dict(found=True, controls=controls), clicks

    def check_button_binding(self, *, direct):
        description, window, (action, other) = self.button_form()
        result = dict(name="result", status="passed", diagnostics=[], value=None, form_issues=[])
        if direct:
            action.update(record_id=42, action="click")
            result.update(value="clicked:1", actions=[action], click=action)
            window.update(actions=[action], click=action, click_requested=42)
            publish = self.linked_action_result("click_id=42", result, window, description)
        else:
            step = dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON")
            call = dict(returned=True, complete=True, diagnostics=[], messages=[])
            record = dict(step, status="passed", issue=None, action=action, calls=[call],
                          round_trip=dict(call, calls=1), form_open=True)
            result["steps"] = window["steps"] = [record]
            publish = self.linked_action_result('steps=[{click="Start"}]', result, window, description, [step])
        publish()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        for case, change in (("other control", other), ("wrong hwnd", dict(button=other["button"])),
                             ("wrong id", dict(control_id=4152)), ("float", dict(control_id=4153.0))):
            with self.subTest(case=case), patch.dict(action, change):
                publish()
                self.status(code="invalid_report")
        if not direct:
            with self.subTest(case="steps only"), patch.dict(step, record_id=43):
                publish()
                self.status(code="invalid_report")
            for change in (dict(record_id=43), dict(element_class="CHECKBOX")):
                with self.subTest(case=change), patch.dict(step, change), patch.dict(record, change):
                    publish()
                    self.status(code="invalid_report")
            with (self.subTest(case="changed all but description"), patch.dict(action, other),
                  patch.dict(step, record_id=43), patch.dict(record, record_id=43)):
                publish()
                self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
            # Caption fallback is case-insensitive, without the accelerator.
            description["controls"][0]["identifier"] = ""
            description["controls"][1]["caption"] = window["controls"][1]["text"] = "Stop"
            description["controls"][0]["caption"] = window["controls"][0]["text"] = action["button"]["text"] = "S&tart"
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            description["controls"][1]["caption"] = window["controls"][1]["text"] = "START"
            publish()
            self.status(code="invalid_report")
        else:
            with patch.dict(action, other):
                publish()
                self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def test_form_action_click_target(self):
        self.check_button_binding(direct=False)

    def test_form_action_click_id_target(self):
        self.check_button_binding(direct=True)

    def check_field_binding(self, kind, element_class, *, reopen=False, dialog=False):
        description = {"controls": [
            {"id": 31, "identifier": "Name", "class": element_class},
            {"id": 32, "identifier": "Other", "caption": "&Name", "class": element_class}],
            "browser": {"position": 1, "columns": 2}}
        controls = [{"id": n, "hwnd": h, "class": element_class, "children": []}
                    for n, h in ((4155, 100), (4152, 200))]
        if element_class == "1CEDIT":
            for control in controls:
                control["children"] = [{"hwnd": control["hwnd"] + 1, "class": "Edit", "id": 0}]

        def recipient(control):
            if kind == "select":
                return dict(control_id=control["id"], hwnd=control["hwnd"])
            editor = (control["children"] or [control])[0]
            return dict(control_id=control["id"], field=dict(hwnd=control["hwnd"]),
                        target={k: editor[k] for k in ("hwnd", "id", "class")})

        action = dict(recipient(controls[0]), requested=True, returned=True, text=SECRET)
        if kind == "input":
            action.update(found=True, message="WM_CHAR", characters_sent=len(SECRET))
        else:
            action["combo" if element_class == "COMBOBOX" else "listbox"] = True
            action.update(selection_verified=True, selected_index=0, after=dict(index=0, text=SECRET))
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        window = dict(found=True, controls=controls)
        declarations, resolved, records = [], [], []
        if reopen:
            declarations.append("{reopen=true}")
            resolved.append(dict(index=1, kind="reopen", target="reopen"))
            records.append(dict(resolved[0], status="passed", issue=None, closed_before_reopen=True, reopened=window,
                                round_trip=dict(trip, reopen_return="1", reopen_same="1")))
            window = deepcopy(window)
            window["controls"][0]["hwnd"] = 777
        declarations.append(f'{{{kind}="Name",text="{SECRET}"}}')
        step = dict(index=len(resolved) + 1, kind=kind, target="Name", text=SECRET, record_id=31,
                    element_class=element_class)
        resolved.append(step)
        record = dict(step, status="passed", issue=None, action=action)
        records.append(record)
        if dialog:
            record.update(modal={"text": "Confirm"})
            declarations.append('{dialog="Confirm",button="Yes"}')
            resolved.append(dict(index=step["index"] + 1, kind="dialog", target="Confirm", button="Yes",
                                 chain=step["index"], last=True))
            records.append(dict(resolved[-1], status="passed", issue=None, window=record["modal"],
                                answer=dict(requested=True), action=action))
        records[-1].update(round_trip=trip, form_open=True)
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], steps=records, value=None)
        window["steps"] = records
        publish = self.linked_action_result("steps=[" + ",".join(declarations) + "]", result, window,
                                            description, resolved)
        publish()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        if kind == "input":
            for focus in (None, {"hwnd": 200}):
                with self.subTest(focus=focus), patch.dict(action, focus_after=focus):
                    publish()
                    self.assertEqual(self.status()["tests"], "passed")
            for hwnd in {action["field"]["hwnd"], action["target"]["hwnd"]}:
                with self.subTest(retained=hwnd), patch.dict(action, focus_after={"hwnd": hwnd}):
                    publish()
                    self.status(code="invalid_report")
        other = recipient(controls[1])
        for change in (other, *({k: v} for k, v in other.items()), dict(control_id=4155.0)):
            with self.subTest(fields=list(change)), patch.dict(action, change):
                publish()
                self.status(code="invalid_report")
        with (self.subTest(case="another record in every file except description"), patch.dict(action, other),
              patch.dict(step, record_id=32), patch.dict(record, record_id=32)):
            publish()
            self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
        with (self.subTest(case="class"), patch.dict(step, element_class="BUTTON"),
              patch.dict(record, element_class="BUTTON")):
            publish()
            self.status(code="invalid_report")
        with patch.dict(action, clear=True, returned=True):
            publish()
            self.assertEqual(self.status()["tests"], "passed")

    def test_field_binding_input_editor(self):
        self.check_field_binding("input", "1CEDIT")

    def test_field_binding_input_after_reopen(self):
        self.check_field_binding("input", "BMASKED", reopen=True)

    def test_input_leave_after_dialog_joins_both_action_records(self):
        step = dict(index=1, kind="input", target="Name", text=SECRET, record_id=31, element_class="1CEDIT")
        dialog = dict(index=2, kind="dialog", target="Confirm", button="Yes", chain=1, last=True)
        action = dict(requested=True, field=dict(hwnd=10), target=dict(hwnd=11), characters_sent=len(SECRET))
        modal = dict(text="Confirm")
        first = dict(step, status="passed", issue=None, modal=modal, action=action)
        last = dict(dialog, status="passed", issue=None, window=modal, answer=dict(requested=True),
                    form_open=True, action=dict(returned=True), round_trip=dict(returned=True, complete=True))
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], steps=[first, last], value=None)
        window = dict(found=True, steps=result["steps"])
        params = f'steps=[{{input="Name",text="{SECRET}"}},{{dialog="Confirm",button="Yes"}}]'
        publish = self.linked_action_result(params, result, window, None, [step, dialog])
        publish()
        self.assertEqual(self.status()["tests"], "passed")
        for hwnd in (10, 11):
            with self.subTest(hwnd=hwnd):
                last["action"]["focus_after"] = dict(hwnd=hwnd)
                publish()
                self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def test_field_binding_select_combo(self):
        self.check_field_binding("select", "COMBOBOX")

    def test_field_binding_select_list_with_dialog(self):
        self.check_field_binding("select", "LISTBOX", dialog=True)

    def test_linked_recipient_type_action(self):
        description = {"controls": [{"id": 10, "class": "1CEDIT"}, {"id": 20, "class": "1CEDIT"}]}
        controls = [dict(id=4153, hwnd=11, inside_client=True), dict(id=4152, hwnd=12, inside_client=True)]
        action = dict(action="type", record_id=10, control_id=4153, found=True, returned=True, text=SECRET,
                      target=dict(id=4153, hwnd=11), field=dict(hwnd=11, inside_client=True))
        window = dict(found=True, controls=controls, actions=[action])
        result = dict(name="result", status="passed", diagnostics=[], value=None, actions=[action])
        publish = self.linked_action_result(f'actions="type:10={SECRET}"', result, window, description)
        publish()
        self.assertEqual(self.status()["tests"], "passed")
        for change in (dict(control_id=4152), dict(field=dict(hwnd=12, inside_client=True)), dict(target=controls[1])):
            with self.subTest(case=list(change)), patch.dict(action, change):
                publish()
                self.status(code="invalid_report")

    def test_linked_recipient_read_steps(self):
        description = {"controls": [{"id": 42, "identifier": "List", "class": "COMBOBOX"},
                                    {"id": 43, "identifier": "Other", "class": "COMBOBOX"}]}
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        inspection = dict(items=[SECRET], selected_index=0, selected_text=SECRET, enabled=True,
                          visible=True, read_only_verified=True)
        resolved = [dict(kind="check", enabled=True, expect="enabled"),
                    dict(kind="inspect_combo"), dict(kind="check_combo", items=[SECRET])]
        records = []
        for i, step in enumerate(resolved, 1):
            step.update(index=i, target="List", record_id=42, element_class="COMBOBOX")
            details = dict(state=dict(enabled=True)) if i == 1 else dict(combo_inspection=inspection)
            records.append(dict(step, status="passed", issue=None, form_open=True, round_trip=trip, **details))
        window = dict(found=True, controls=[dict(id=4152), dict(id=4153)], steps=records)
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], value=None, steps=records)
        parameters = ('steps=[{check="List",enabled=true},{inspect_combo="List"},'
                      f'{{check_combo="List",items=["{SECRET}"]}}]')
        publish = self.linked_action_result(parameters, result, window, description, resolved)
        publish()
        self.assertEqual(self.status()["tests"], "passed")
        for step, record in zip(resolved, records):
            with (self.subTest(kind=step["kind"]), patch.dict(step, record_id=43),
                  patch.dict(record, record_id=43)):
                publish()
                self.status(code="invalid_report")
        # The watcher puts the window id only in the separate snapshot.
        path = self.folder / "form" / "combo-step-0002.json"
        for number, code in ((4153, None), (4152, "invalid_report")):
            atomic_json(path, dict(schema_version=1, kind="combobox_inspection", target="List",
                                   step_index=2, record_id=42, window_id=number, **inspection))
            records[1]["inspection_file"] = dict(path="form/" + path.name, size=path.stat().st_size,
                                                 sha256=sha256_bytes(path.read_bytes()), complete=True, schema_version=1)
            publish(path)
            self.status(code=code)

    def test_form_action_after_opening_document(self):
        description, window, (action, other) = self.button_form()
        journal = {"controls": [{"id": 42, "identifier": "Start", "class": "BUTTON", "caption": "New"}]}
        initial = dict(found=True, controls=[{"id": 4152, "hwnd": 888, "class": "Button", "text": "New"}])
        steps = [dict(index=1, kind="create", target="Invoice"),
                 dict(index=2, kind="click", target="Start", record_id=42, element_class="BUTTON")]
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        opened = dict(steps[0], status="passed", issue=None, created_form=window, new_form_verified=True,
                      form_open=True, round_trip=dict(trip, journal_new="1"))
        click = dict(steps[1], status="passed", issue=None, action=action, form_open=True, round_trip=trip)
        initial["steps"] = [opened, click]
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], value=None, steps=initial["steps"])
        parameters = 'fixture_mode="journal"\nfixture_setup="synthetic"\nsteps=[{create="Invoice"},{click="Start"}]'
        publish = self.linked_action_result(parameters, result, initial, journal, steps, created=description)
        publish()
        self.assert_read_only()
        for change in (other, dict(button=dict(action["button"], hwnd=888))):
            with self.subTest(case=change), patch.dict(action, change):
                publish()
                self.status(code="invalid_report")

    def test_form_action_click_after_reopen_without_resolved_file(self):
        description, window, (action, other) = self.button_form()
        initial = deepcopy(window)
        initial["controls"][0]["hwnd"] = 777
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        reopen = dict(index=1, kind="reopen", target="reopen", status="passed", issue=None,
                      closed_before_reopen=True, reopened=window, round_trip=dict(trip, reopen_return="1", reopen_same="1"))
        click = dict(index=2, kind="click", target="Run", status="passed", issue=None, action=action, round_trip=trip)
        initial["steps"] = [reopen, click]
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], value=None, steps=initial["steps"])
        publish = self.linked_action_result('steps=[{reopen=true},{click="Run"}]', result, initial, description)
        publish()
        self.assertEqual(self.status()["tests"], "passed")
        for change in (other, dict(button=dict(action["button"], hwnd=777))):
            with self.subTest(case=change), patch.dict(action, change):
                publish()
                self.status(code="invalid_report")
        with patch.dict(action, clear=True, returned=True):
            publish()
            self.assertEqual(self.status()["tests"], "passed")

    def check_missing_dialog(self, expectation, *, second=False):
        description, window, (action, other) = self.button_form()
        declarations = ['{click="Start"}']
        click = dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON",
                     dialogs=2 if second else 1)
        steps = [click]
        call = dict(returned=True, complete=True, messages=[], diagnostics=[])
        first = dict(click, status="passed", issue=None, action=action, calls=[call])
        records = [first]
        if second:
            first["modal"] = {"text": "First"}
            declarations.append('{dialog="First",button="OK"}')
            steps.append(dict(index=2, kind="dialog", target="First", button="OK", chain=1, last=False))
            records.append(dict(steps[-1], status="passed", issue=None, window=first["modal"],
                                answer=dict(requested=True), calls=[]))
        else:
            first.update(form_open=True, round_trip=dict(call, calls=1))
        index = len(steps) + 1
        declarations.append('{dialog="Confirm",button="Yes"}')
        steps.append(dict(index=index, kind="dialog", target="Confirm", button="Yes", chain=1, last=True))
        issue = f"step {index} (dialog 'Confirm'): no modal window opened"
        failure = dict(steps[-1], window=None, status="failed", issue=issue)
        records.append(failure)
        result = dict(name="result", status="failed", diagnostics=[], steps=records, form_issues=[issue], value=None)
        window["steps"] = records
        publish = self.linked_action_result("steps=[" + ",".join(declarations) + "]", result, window,
                                            description, steps, expectation=expectation)
        with self.subTest(case="missing"):
            publish()
            data = self.status()
            expected = "failed" if expectation == "passed" else "passed"
            self.assertEqual((data["result"], data["tests"], data["freshness"]), (expected, expected, "inputs_match"))
            self.assertEqual(data, self.independent())
        for case, source, change in (
                ("observed window", failure, dict(window={})),
                ("answered", failure, dict(answer=dict(requested=True))),
                ("deferred", records[-2], dict(modal={})),
                ("other button", action, other),
                ("another reply", failure, dict(round_trip=call)),
                ("wrong chain", failure, dict(chain=2))):
            with self.subTest(case=case), patch.dict(source, change):
                publish()
                self.status(code="invalid_report")
        if not second:
            for change in (dict(round_trip=dict(call, calls=2)), dict(action=dict(returned=False))):
                with self.subTest(case=change), patch.dict(first, change):
                    publish()
                    self.status(code="invalid_report")
            for source, step, change in ((failure, steps[-1], dict(chain=2)), (first, click, dict(dialogs=2))):
                with self.subTest(case=change), patch.dict(source, change), patch.dict(step, change):
                    publish()
                    self.status(code="invalid_report")
        records.pop()
        result["form_issues"] = [f"only {index-1} of {index} steps ran"]
        publish()
        self.status(code="invalid_report")

    def test_form_action_missing_dialog(self):
        self.check_missing_dialog("passed")

    def test_form_action_expected_missing_dialog(self):
        self.check_missing_dialog("failed")

    def test_form_action_second_missing_dialog(self):
        self.check_missing_dialog("failed", second=True)

    def failed_step_result(self, declarations, steps, records, window, description):
        result = dict(name="result", status="failed", diagnostics=[], steps=records, value=None)
        window["steps"] = records
        publish = self.linked_action_result("steps=[" + declarations + "]", result, window,
                                            description, steps, expectation="failed")
        last = records[-1]

        def save(reason, *, code=None):
            last["issue"] = f"step {last['index']} ({last['kind']} {last['target']!r}): {reason}"
            result["form_issues"] = [last["issue"]]
            publish()
            data = self.status(code=code)
            if not code:
                self.assertEqual((data["tests"], data["freshness"]), ("passed", "inputs_match"))
            return data

        return save

    def test_document_failure_reopen_requires_an_actual_failure(self):
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        steps = [dict(index=1, kind="no_message", target="ignored"), dict(index=2, kind="reopen", target="reopen")]
        first = dict(steps[0], round_trip=trip, issue=None, status="passed")
        closing = dict(trip, number=2, reopen_close="1")
        opened = dict(trip, reopen_return="1", reopen_same="1")
        snapshot = dict(open=False, windows=[dict(hwnd=11, exists=False), dict(hwnd=12, exists=False)])
        record = dict(steps[1], status="failed")
        save = self.failed_step_result('{no_message="ignored"},{reopen=true}', steps, [first, record],
                                       dict(found=True), None)
        reason = "previous form closing was not confirmed"
        record["calls"] = [dict(closing, reopen_close="0")]
        save("RuntimeError: the controller did not close the previous form")
        record.update(calls=[closing], closed_before_reopen=False,
                      before_reopen=dict(open=False, windows=[dict(hwnd=11, exists=True, ws_visible=False)]))
        save("RuntimeError: the previous form is still open after controller closing")
        record.update(before_reopen=snapshot, closed_before_reopen=True, reopened=dict(found=True),
                      calls=[closing, dict(opened, number=1002)], round_trip=dict(opened, calls=2))
        with patch.dict(record, reopened=dict(found=True, units=dict(consistent=False))):
            save("RuntimeError: reopened form: positions do not follow one mapping")
        with patch.dict(record, reopened=dict(found=False), form_open=False):
            save("no owned form inspection after reopening")
        with patch.dict(record, form_open=False):
            save("the form closed")
        record["form_open"] = True
        for reply in (dict(opened, reopen_same="0"), dict(opened, complete=False), dict(opened, reopen_error=SECRET)):
            with self.subTest(reply=reply), patch.dict(record, calls=[closing, dict(reply, number=1002)],
                                                       round_trip=dict(reply, calls=2)):
                save(SECRET)
        with self.subTest(case="both calls succeeded"):
            self.assertEqual(save(reason, code="invalid_report"), self.independent(code="invalid_report"))
        with self.subTest(case="only an opening call"), patch.dict(record, calls=record["calls"][1:],
                                                                   round_trip=dict(opened, calls=1)):
            save(reason, code="invalid_report")
        with self.subTest(case="incomplete summary contradicts calls"), patch.dict(record["round_trip"], complete=False):
            save(SECRET, code="invalid_report")

    def test_document_failure_verified_cursor_ignores_form_open(self):
        step = dict(index=1, kind="find_document", target="find_document", open=False)
        record = dict(step, status="failed")
        journal = dict(found=True, chain=[dict(hwnd=10), dict(hwnd=11)])
        save = self.failed_step_result('{find_document=true,open=false}', [step], [record], journal, None)
        save("RuntimeError: journal search cancelled")
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[], journal_match="1",
                    journal_current=SECRET, journal_hwnd="10")
        row = dict(action=dict(returned=True, key="End"), round_trip=trip)
        miss = dict(trip, journal_match="0")
        record.update(search=[dict(row, round_trip=miss)], calls=[dict(miss, number=-101000)])
        save("RuntimeError: document not found within journal search limit")
        record.update(search=[row], calls=[dict(trip, number=-101000)], round_trip=trip, cursor_verified=True)
        reason = "selected journal reference was not verified"
        for state in (True, False):
            with self.subTest(form_open=state):
                record["form_open"] = state
                self.assertEqual(save(reason, code="invalid_report"), self.independent(code="invalid_report"))
        with self.subTest(case="no individual calls"):
            del record["calls"], record["search"], record["form_open"]
            save(reason, code="invalid_report")

    def check_journal_change(self, kind):
        deleting = kind == "journal_deletion"
        field = "journal_deleted" if deleting else "journal_posted"
        parameters = ('steps=[{find_document=true,open=false},{' + kind + '=true,expected="verified"'
                      + (',deleted=true' if deleting else '') + '}]')
        search = dict(index=1, kind="find_document", target="find_document", open=False)
        step = dict(index=2, kind=kind, target=kind, expected="verified")
        if deleting:
            step["deleted"] = True
        before = dict(returned=True, complete=True, messages=[], diagnostics=[], journal_match="1",
                      journal_current=SECRET, journal_hwnd="10", journal_posted="1", journal_deleted="0",
                      journal_value="initial")
        after = dict(before, journal_value="verified", **{field: "1" if deleting else "0"})
        action = dict(requested=True, returned=True, hwnd=11)
        record = dict(step, form_open=True, action=action, menu=dict(enabled=True), status="passed", issue=None)
        suffix = kind.removeprefix("journal_")
        record["before_" + suffix] = before
        record["after_" + suffix] = after
        records = [dict(search, cursor_verified=True, round_trip=dict(before), status="passed", issue=None), record]
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], steps=records, value=None)
        window = dict(found=True, steps=records, chain=[dict(hwnd=10), dict(hwnd=11)])
        publish = self.linked_action_result(parameters, result, window, None, [search, step])

        def verify(code=None):
            number = (-107000 if deleting else -105000) - 4
            record["calls"] = [dict(before, number=number), dict(after, number=number - 1)]
            publish()
            self.assertEqual(self.status(code=code)["tests"], "passed" if code is None else None)

        verify()
        for changes in ({field: before[field]}, dict(journal_current="another"), dict(journal_value="wrong"),
                        dict(journal_match="0"), dict(journal_hwnd="99"), dict(journal_error=SECRET)):
            with self.subTest(changes=changes), patch.dict(after, changes):
                verify("invalid_report")
        with patch.dict(action, returned=False):
            verify("invalid_report")
        with patch.dict(record["menu"], enabled=False):
            verify("invalid_report")
        verify()
        record["calls"][-1][field] = before[field]
        publish()
        self.status(code="invalid_report")
        del record["calls"], record["before_" + suffix], record["after_" + suffix]
        publish()
        self.assertEqual(self.status()["tests"], "passed")

    def test_journal_unpost_checks_saved_outcome(self):
        self.check_journal_change("journal_unpost")

    def test_journal_deletion_checks_saved_outcome(self):
        self.check_journal_change("journal_deletion")

    def test_journal_cancel_disabled_menu_and_clearing_a_mark(self):
        for kind, field in (("journal_unpost", "journal_posted"), ("journal_deletion", "journal_deleted")):
            with self.subTest(kind=kind):
                step = {kind: True, "cancel": True, "expected": "kept"}
                if kind == "journal_deletion":
                    step["deleted"] = False
                before = {field: "1", "journal_current": SECRET}
                after = dict(before, journal_value="kept")
                record = dict(index=1, kind=kind, target=kind, status="passed", issue=None,
                              action=dict(requested=True, returned=True), confirmation=dict(hwnd=3),
                              answer=dict(requested=True))
                suffix = kind.removeprefix("journal_")
                record["before_" + suffix], record["after_" + suffix] = before, after
                run_status77._check_steps([step], [record], failed=False)
                after[field] = "0"
                with self.assertRaises(project_status77.ConnectionBlocked):
                    run_status77._check_steps([step], [record], failed=False)
                step["cancel"] = False
                if kind == "journal_unpost":
                    step["enabled"] = False
                    before[field] = "0"
                    record.update(action=dict(requested=False), menu=dict(enabled=False))
                    del record["confirmation"], record["answer"]
                run_status77._check_steps([step], [record], failed=False)
                if kind == "journal_deletion":
                    before[field] = "0"
                    with self.assertRaises(project_status77.ConnectionBlocked):
                        run_status77._check_steps([step], [record], failed=False)

    def check_failed_journal_command(self, kind):
        deleting = kind == "journal_deletion"
        field = "journal_deleted" if deleting else "journal_posted"
        declarations = ('{find_document=true,open=false},{' + kind + '=true,expected="verified"'
                        + (',deleted=true' if deleting else '') + '}')
        search = dict(index=1, kind="find_document", target="find_document", open=False)
        step = dict(index=2, kind=kind, target=kind, expected="verified")
        if deleting:
            step["deleted"] = True
        before = dict(returned=True, complete=True, diagnostics=[], journal_match="1", journal_hwnd="10",
                      journal_current=SECRET, journal_posted="1", journal_deleted="0", journal_value="initial")
        after = dict(before, journal_value="verified")
        record = dict(step, status="failed", action=dict(requested=True, returned=True))
        records = [dict(search, status="passed", issue=None, cursor_verified=True, round_trip=dict(before)), record]
        journal = dict(found=True, chain=[dict(hwnd=10), dict(hwnd=11)])
        save = self.failed_step_result(declarations, [search, step], records, journal, None)
        suffix = kind.removeprefix("journal_")
        number = (-107000 if deleting else -105000) - 4
        record["before_" + suffix] = before
        record["calls"] = [dict(before, number=number)]
        with patch.dict(record["action"], returned=False):
            save("RuntimeError: command did not finish")
        record["after_" + suffix] = after
        reason = ("RuntimeError: saved deletion mark/document/entries differ from expectation" if deleting
                  else "RuntimeError: saved document/entries after native unpost differ from expectation")
        del record["calls"]
        save(reason)
        after[field] = "1" if deleting else "0"
        save(reason, code="invalid_report")
        for changes in (dict(journal_current="other"), dict(journal_hwnd="19"), dict(journal_match="0"),
                        dict(complete=False), dict(journal_value="different")):
            with self.subTest(changes=changes), patch.dict(after, changes):
                save(reason)
        record["calls"] = [dict(before, number=number), dict(after, number=number - 1)]
        save(reason, code="invalid_report")
        del record["after_" + suffix]
        save(reason, code="invalid_report")

    def test_failed_unpost_requires_a_real_failure(self):
        self.check_failed_journal_command("journal_unpost")

    def test_failed_deletion_requires_a_real_failure(self):
        self.check_failed_journal_command("journal_deletion")

    def test_journal_confirmation_matches_command_and_intent(self):
        for kind in ("journal_unpost", "journal_deletion"):
            for cancel in (False, True):
                step = {kind: True, "expected": "checked", "cancel": cancel}
                title = "Подтвердите отмену проведения документа !"
                if kind == "journal_deletion":
                    step["deleted"] = True
                    title = "Объект будет помечен на удаление !"
                buttons = [dict(id=i, hwnd=100 + i, text=text) for i, text in ((6, "&Да"), (7, "&Нет"))]
                chosen = dict(buttons[int(cancel)])
                modal = {"class": "#32770", "text": title, "hwnd": 23,
                         "children": [dict(b, **{"class": "Button"}) for b in buttons]}
                record = dict(index=1, kind=kind, target=kind, status="passed", issue=None,
                              confirmation=modal, answer=dict(requested=True, button=chosen))
                run_status77._check_steps([step], [record], failed=False)
                for key in ("id", "text", "hwnd"):
                    with self.subTest(kind=kind, cancel=cancel, key=key), patch.dict(
                            chosen, {key: buttons[int(not cancel)][key]}):
                        with self.assertRaises(project_status77.ConnectionBlocked):
                            run_status77._check_steps([step], [record], failed=False)
                del record["confirmation"]
                chosen.clear()
                chosen["id"] = 6 if cancel else 7
                with self.assertRaises(project_status77.ConnectionBlocked):
                    run_status77._check_steps([step], [record], failed=False)
                del record["answer"]["button"]
                run_status77._check_steps([step], [record], failed=False)

    def test_journal_window_evidence_survives_short_confirmation_answers(self):
        for kind, deleted, question in (
                ("journal_unpost", None, "Подтвердите отмену проведения документа !"),
                ("journal_deletion", True, "Объект будет помечен на удаление !"),
                ("journal_deletion", False, "Подтвердите отмену удаления объекта !")):
            for cancel in (True, False):
                step = {kind: True, "expected": "verified", "cancel": cancel}
                if deleted is not None:
                    step["deleted"] = deleted
                static = {"class": "Static", "text": question, "parent": 10}
                buttons = [{"class": "Button", "id": i, "text": text, "parent": 10, "hwnd": i + 10}
                           for i, text in ((6, "&Да"), (7, "Нет"))]
                chosen, other = buttons[int(cancel)], buttons[int(not cancel)]
                modal = {"class": "#32770", "text": question, "hwnd": 10, "children": [static, *buttons]}
                record = dict(index=1, kind=kind, target=kind, status="passed", issue=None, confirmation=modal)
                for answer in (dict(requested=True, button=dict(id=chosen["id"])), dict(requested=True), None):
                    if answer is None:
                        del record["answer"]
                    else:
                        record["answer"] = answer
                    with self.subTest(kind=kind, deleted=deleted, cancel=cancel, answer=answer):
                        run_status77._check_steps([step], [record], failed=False)
                        with patch.dict(modal, text="1C"):
                            run_status77._check_steps([step], [record], failed=False)
                        with patch.dict(static, text="other question"):
                            with self.assertRaises(project_status77.ConnectionBlocked):
                                run_status77._check_steps([step], [record], failed=False)
                        for replacement in ([], [dict(chosen, visible=False)], [dict(chosen, parent=20)],
                                            [dict(chosen, id=other["id"])], [chosen, dict(chosen, hwnd=30)]):
                            with patch.dict(modal, children=[static, other, *replacement]):
                                with self.assertRaises(project_status77.ConnectionBlocked):
                                    run_status77._check_steps([step], [record], failed=False)
                del record["confirmation"]
                run_status77._check_steps([step], [record], failed=False)

    def test_journal_period_real_and_contradicted_failures(self):
        step = dict(index=1, kind="journal_period", target="journal_period", start="2026-02-01", end="2026-02-28")
        before = dict(returned=True, complete=True, diagnostics=[], journal_start="2026:1:1", journal_end="2026:1:31")
        after = dict(before, journal_start="2026:2:1", journal_end="2026:2:27")
        record = dict(step, status="failed", period_closed=True, answer=dict(requested=True),
                      before_period=before, after_period=after)
        save = self.failed_step_result('{journal_period=true,start="2026-02-01",end="2026-02-28"}',
                                       [step], [record], dict(found=True), None)
        reason = "RuntimeError: journal period mismatch"
        save(reason)
        after["journal_end"] = "2026:2:28"
        save(reason, code="invalid_report")

    def test_journal_period_basis_and_subordinate_return_are_not_unchecked(self):
        def verify(step, record, changes):
            kind = next(iter(step))
            target = kind if step[kind] is True else step[kind]
            record.update(index=1, kind=kind, target=target, status="passed", issue=None)
            run_status77._check_steps([step], [record], failed=False)
            for key, change in changes.items():
                with self.subTest(kind=kind, key=key), patch.dict(record[key], change):
                    with self.assertRaises(project_status77.ConnectionBlocked):
                        run_status77._check_steps([step], [record], failed=False)

        trip = dict(returned=True, complete=True, diagnostics=[])
        initial = dict(trip, journal_start="2026:1:1", journal_end="2026:1:31")
        selected = dict(trip, journal_start="2026:2:1", journal_end="2026:2:28")
        for cancel in (True, False):
            verify(dict(journal_period=True, start="2026-02-01", end="2026-02-28", cancel=cancel),
                   dict(before_period=initial, after_period=dict(initial if cancel else selected),
                        action=dict(posted=True), period_closed=True, answer=dict(requested=True)),
                   dict(after_period=dict(journal_end="2026:2:27"), action=dict(posted=False)))
        source = dict(trip, journal_current=SECRET, journal_value="before", journal_posted="1", journal_deleted="0")
        verify(dict(journal_basis="Doc", cancel=True),
               dict(before_basis=source, after_cancel=dict(source), chooser_closed=True, action=dict(returned=True)),
               dict(after_cancel=dict(journal_current="different"), action=dict(returned=False)))
        verify(dict(journal_children=True, expected="before"),
               dict(before_children=source, after_children=dict(source), return_verified=True),
               dict(after_children=dict(journal_value="changed")))
        changed = dict(source, journal_value="after")
        verify(dict(journal_children=True, expected="before", edit=True, expected_after="after"),
               dict(before_children=source, calls=[source, dict(trip, journal_current="child")],
                    editing_return=dict(after_children=changed, calls=[trip, changed], return_verified=True)),
               dict(editing_return=dict(return_verified=False)))

    def check_reopen_caption(self, *, failed):
        description, initial, _ = self.button_form()
        window = deepcopy(initial)
        window["units"] = dict(consistent=True)
        control = window["controls"][0]
        steps = [dict(index=1, kind="no_message", target="ignored"),
                 dict(index=2, kind="reopen", target="reopen", caption_control="Start", caption_text="Updated")]
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        first = dict(steps[0], status="passed", issue=None, round_trip=trip)
        record = dict(steps[1], closed_before_reopen=True, reopened=window, issue=None,
                      runtime_caption_expectations={"Start": "Updated"}, status="failed" if failed else "passed",
                      round_trip=dict(trip, reopen_return="1", reopen_same="1"))
        declarations = '{no_message="ignored"},{reopen=true,caption_control="Start",caption_text="Updated"}'
        if failed:
            save = self.failed_step_result(declarations, steps, [first, record], initial, description)
            problem = "RuntimeError: reopened form: control 42 (BUTTON) shows '&Run', described 'Updated'"
            self.assertEqual(save(problem), self.independent())
            save(problem.replace("&Run", SECRET), code="invalid_report")
            control["text"] = "Updated"
            save(problem, code="invalid_report")
        else:
            record["form_open"] = True
            initial["steps"] = [first, record]
            result = dict(name="result", status="passed", steps=initial["steps"], form_issues=[], diagnostics=[], value=None)
            publish = self.linked_action_result("steps=[" + declarations + "]", result, initial, description, steps)
            publish()
            self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
            control["text"] = "Updated"
            publish()
            self.assertEqual(self.status()["result"], "passed")
            with patch.dict(record, runtime_caption_expectations={"Start": SECRET}):
                publish()
                self.status(code="invalid_report")

    def test_document_reopen_caption_error(self):
        self.check_reopen_caption(failed=True)

    def test_document_reopen_caption_success(self):
        self.check_reopen_caption(failed=False)

    def check_document_window(self, kind, *, failed=False):
        existing = kind == "find_document"
        declaration = "find_document=true" if existing else 'create="Invoice"'
        step = dict(index=1, kind=kind, target=kind if existing else "Invoice")
        flag = "existing_form_verified" if existing else "new_form_verified"
        key = "opened_form" if existing else "created_form"
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        answer = dict(trip, journal_hwnd="22")
        inspected = dict(found=True, chain=[dict(hwnd=21), dict(hwnd=22), dict(hwnd=23)], units=dict(consistent=True))
        record = dict(step, round_trip=answer, form_open=True, action=dict(returned=True), status="passed", issue=None)
        record.update({flag: True, key: inspected})
        if existing:
            answer.update(journal_opened="1", journal_reference=SECRET, journal_match="1")
            cursor = dict(trip, journal_current=SECRET, journal_hwnd="10", journal_match="1")
            record.update(search=[dict(action=dict(returned=True, key="End"), round_trip=cursor)],
                          calls=[dict(cursor, number=-101000), dict(answer, number=1)])
        else:
            answer["journal_new"] = "1"
        journal = dict(found=True, chain=[dict(hwnd=10), dict(hwnd=11)], steps=[record])
        if failed:
            record["status"] = "failed"
            save = self.failed_step_result("{" + declaration + "}", [step], [record], journal, None)
            with patch.dict(record):
                del record[flag], record["form_open"]
                with patch.dict(inspected, found=False):
                    save("RuntimeError: document form not found")
                with patch.dict(inspected, chain=[dict(hwnd=21)]):
                    save("RuntimeError: form identity/layout mismatch")
            with patch.dict(record, form_open=False):
                save("the form closed")
            save("document form was not verified", code="invalid_report")
            return
        result = dict(name="result", status="passed", diagnostics=[], form_issues=[], steps=[record], value=None)
        mode = "journal_existing" if existing else "journal"
        params = f'fixture_mode="{mode}"\nfixture_setup="synthetic"\nsteps=[{{{declaration}}}]'
        publish = self.linked_action_result(params, result, journal, dict(controls=[]), [step], created=dict(controls=[]))
        publish()
        self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(inspected, chain=[dict(hwnd=22)]):
            publish()
            self.assertEqual(self.status()["tests"], "passed")
        for change in (dict(found=False), dict(error=SECRET), dict(units=dict(consistent=False)),
                       dict(chain=[dict(hwnd=21), dict(hwnd=23), dict(hwnd=22)]), dict(chain=[])):
            with self.subTest(change=change), patch.dict(inspected, change):
                publish()
                self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
        if existing:
            with patch.dict(record["search"][0]["round_trip"], journal_match="0"):
                publish()
                self.status(code="invalid_report")
        with patch.dict(journal, chain=[dict(hwnd=10), dict(hwnd=22)]):
            publish()
            self.status(code="invalid_report")
        with patch.dict(record["action"], returned=False):
            publish()
            self.status(code="invalid_report")
        with patch.dict(record):
            del record[key]
            publish()
            self.assertEqual(self.status()["tests"], "passed")

    def test_document_window_find(self):
        self.check_document_window("find_document")

    def test_document_window_create(self):
        self.check_document_window("create")

    def test_document_failure_find(self):
        self.check_document_window("find_document", failed=True)

    def test_document_failure_create(self):
        self.check_document_window("create", failed=True)

    def test_failed_modal_menu_handled(self):
        description, window, (action, _) = self.button_form()
        action.update(menu_closed=True, selected_index=0,
                      menu_items=[dict(text=SECRET, separator=False, enabled=True, submenu=False)])
        step = dict(index=1, kind="menu", target="Start", item=SECRET, record_id=42, element_class="BUTTON")
        call = dict(returned=True, complete=True, messages=[], diagnostics=[])
        record = dict(step, status="failed", form_open=True, action=action, calls=[call], round_trip=dict(call, calls=1))
        save = self.failed_step_result(f'{{menu="Start",item="{SECRET}"}}', [step], [record], window, description)
        reason = "the button menu was not handled"
        with patch.dict(action, clear=True, refused=SECRET):
            save(SECRET)
        with patch.dict(action, clear=True, returned=True, menu_closed=False):
            save(reason)
        with patch.dict(record, form_open=False):
            save("the form closed")
        with patch.dict(record, calls=[dict(call, complete=False)], round_trip=dict(call, complete=False, calls=1)):
            save("the step's messages were not saved completely")
        with self.subTest(case="menu handled"):
            self.assertEqual(save(reason, code="invalid_report"), self.independent(code="invalid_report"))
        with self.subTest(case="no other failure"):
            save("the form closed", code="invalid_report")

    def test_failed_modal_menu_expected_frame(self):
        description, window, (action, _) = self.button_form()
        action.update(menu_closed=True, selected_index=0,
                      menu_items=[dict(text="Open", separator=False, enabled=True, submenu=False)])
        step = dict(index=1, kind="menu", target="Start", item="Open", opens="Report",
                    record_id=42, element_class="BUTTON")
        record = dict(step, status="failed", form_open=True, action=action,
                      round_trip=dict(returned=True, complete=True, diagnostics=[]))
        save = self.failed_step_result('{menu="Start",item="Open",opens="Report"}', [step], [record],
                                         window, description)
        reason = "expected window 'Report' did not open"
        save(reason)
        with patch.dict(action, opened_frame=dict(text="Report")):
            save(reason, code="invalid_report")

    def test_failed_modal_intermediate_answer(self):
        description, window, (action, _) = self.button_form()
        modal = {"text": "First"}
        steps = [dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON", dialogs=2),
                 dict(index=2, kind="dialog", target="First", button="OK", chain=1, last=False),
                 dict(index=3, kind="dialog", target="Second", button="Yes", chain=1, last=True)]
        first = dict(steps[0], status="passed", issue=None, modal=modal, action=action, calls=[])
        record = dict(steps[1], status="failed", window=modal, answer=dict(requested=False, error=SECRET))
        save = self.failed_step_result('{click="Start"},{dialog="First",button="OK"},{dialog="Second",button="Yes"}',
                                         steps, [first, record], window, description)
        reason = "the window was not answered: " + SECRET
        save(reason)
        record.update(answer=dict(requested=True), calls=[], modal={"text": "Second"})
        save(reason, code="invalid_report")

    def test_failed_modal_escape_and_closing(self):
        description, window, (action, _) = self.button_form()
        modal = {"text": "Prompt", "hwnd": 10, "class": "#32770", "children": [{"class": "Edit", "hwnd": 11}]}
        steps = [dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON", dialogs=1),
                 dict(index=2, kind="dialog", target="Prompt", key="Escape", chain=1, last=True, closes=True)]
        first = dict(steps[0], status="passed", issue=None, modal=modal, action=action)
        answer = dict(requested=True, dialog=10, key="Escape", dialog_closed=False)
        record = dict(steps[1], status="failed", window=modal, answer=answer)
        save = self.failed_step_result('{click="Start"},{dialog="Prompt",key="Escape",closes=true}',
                                         steps, [first, record], window, description)
        save("Escape did not close the input dialog")
        answer.update(dialog_closed=True)
        record.update(action=action, round_trip=dict(returned=True, complete=True, diagnostics=[]), form_open=True)
        save("the form did not close")
        record.update(form_open=False)
        save("the form did not close", code="invalid_report")

    def test_failed_modal_dialog_answered(self):
        description, window, (action, _) = self.button_form()
        button = dict(hwnd=12, id=1, text="&Yes")
        modal = dict(hwnd=10, text="Confirm", children=[dict(button, parent=10, **{"class": "Button"})])
        answer = dict(requested=True, button=button, identity_rechecked=True)
        steps = [dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON", dialogs=1),
                 dict(index=2, kind="dialog", target="Confirm", button="Yes", chain=1, last=True)]
        call = dict(returned=True, complete=True, messages=[], diagnostics=[])
        first = dict(steps[0], status="passed", issue=None, modal=modal, action=action, calls=[call])
        record = dict(steps[1], status="failed", window=modal, answer=answer, action=action, calls=[call],
                      round_trip=dict(call, calls=2), form_open=True)
        save = self.failed_step_result('{click="Start"},{dialog="Confirm",button="Yes"}', steps,
                                         [first, record], window, description)
        with patch.dict(record, form_open=False):
            save("the form closed")
        with patch.dict(record, calls=[dict(call, complete=False)], round_trip=dict(call, complete=False, calls=2)):
            save("the step's messages were not saved completely")
        with patch.dict(record):
            for key in ("round_trip", "form_open", "action", "calls"):
                del record[key]
            record["answer"] = dict(refused=SECRET)
            save(SECRET)
            record["answer"] = dict(requested=False, error=SECRET)
            save("the window was not answered: " + SECRET)
        with self.subTest(case="answered and open"):
            data = save("the form closed", code="invalid_report")
            self.assertEqual(data, self.independent(code="invalid_report"))
        for change in (dict(round_trip=dict(call, calls=1), form_open=False),
                       dict(answer=dict(answer, button=dict(button, hwnd=13)), form_open=False),
                       dict(round_trip=dict(call, complete=False, calls=2))):
            with self.subTest(case=list(change)), patch.dict(record, change):
                save("the form closed", code="invalid_report")

    def test_resume_audit_failed_value_matches_complete_reply(self):
        report, result, publish = self.expected_form_failure("result", parameters='steps=[{value="Name",text=" 42 "}]')
        resolved = dict(index=1, kind="value", target="Name", text=" 42 ")
        path = self.folder / "form" / "steps.json"
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, [resolved])
        record = dict(resolved, status="failed", form_open=True)
        result["steps"] = [record]
        window = dict(found=True, steps=[record])
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[SECRET], value="42")

        def save(reason, reply):
            record["issue"] = f"step 1 (value 'Name'): {reason}"
            result["form_issues"] = [record["issue"]]
            record["round_trip"] = reply
            publish(window, path)

        for reason, reply in (("is '43', expected ' 42 '", dict(trip, value="43")),
                              ("1C did not read the attribute: " + SECRET, dict(trip, value_error=SECRET)),
                              ("no value in 1C's answer", {k: v for k, v in trip.items() if k != "value"}),
                              ("the step's messages were not saved completely", dict(trip, complete=False)),
                              ("1C reported an error", dict(trip, diagnostics=[dict(line=1, message=SECRET)]))):
            with self.subTest(reason=reason):
                save(reason, reply)
                self.assertEqual(self.status()["tests"], "passed")
        record["form_open"] = False
        save("the form closed", trip)
        self.assertEqual(self.status()["tests"], "passed")
        record["form_open"] = True
        for value in ("42", "  42\t"):
            with self.subTest(value=value):
                save("is '43', expected ' 42 '", dict(trip, value=value))
                self.status(code="invalid_report")
        legacy_report(report)
        del report["comparison"], record["form_open"]
        save("is '43', expected ' 42 '", trip)
        self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def test_failed_check_combo_must_agree_with_linked_items(self):
        report, result, publish = self.expected_form_failure(
            "result", parameters='steps=[{check_combo="List",items=["a",""]}]')
        inspection = dict(items=["a"], selected_text=None, selected_index=None, visible=True, enabled=True,
                          read_only_verified=True)
        trip = dict(returned=True, complete=True, diagnostics=[])
        difference = dict(index=1, path="/items/1", expected="", actual=None, expected_present=True, actual_present=False)
        mismatch = dict(matches=False, expected_count=2, actual_count=1, first_difference=difference)
        issue = ("step 1 (check_combo 'List'): COMBOBOX items[1]: expected '', actual <absent> "
                 "(expected count 2, actual count 1)")
        record = dict(index=1, kind="check_combo", target="List", items=["a", ""], record_id=42, window_id=4152,
                      combo_inspection=inspection, combo_comparison=mismatch, round_trip=trip, form_open=True,
                      status="failed", issue=issue)
        result.update(steps=[record], form_issues=[issue])
        window = dict(found=True, steps=[record])
        path = self.folder / "form" / "combo-step-0001.json"
        path.parent.mkdir(exist_ok=True)

        def save():
            atomic_json(path, dict(schema_version=1, kind="combobox_inspection", step_index=1, target="List",
                                   record_id=42, window_id=4152, **inspection))
            record["inspection_file"] = dict(path="form/combo-step-0001.json", size=path.stat().st_size,
                                             sha256=sha256_bytes(path.read_bytes()), complete=True, schema_version=1)
            publish(window, path)

        save()
        self.assertEqual(self.status()["tests"], "passed")
        for change in (dict(matches=True), dict(actual_count=2),
                       dict(first_difference=dict(difference, actual_present=True))):
            with self.subTest(field=next(iter(change))), patch.dict(mismatch, change):
                save()
                self.status(code="invalid_report")
        inspection["items"].append("")
        record["combo_comparison"] = dict(matches=True, expected_count=2, actual_count=2, first_difference=None)
        save()
        with self.subTest(case="matched"):
            self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
        # The watcher can publish a comparison only after these checks.
        for change in (dict(form_open=False), dict(round_trip=dict(trip, complete=False)),
                       dict(round_trip=dict(trip, diagnostics=[dict(line=1, message=SECRET)]))):
            with self.subTest(case=change), patch.dict(record, change):
                save()
                self.status(code="invalid_report")
        del record["inspection_file"], record["combo_comparison"]
        path.unlink()
        legacy_report(report)
        del report["comparison"]
        publish(window)
        with self.subTest(case="inline"):
            self.status(code="invalid_report")
        record["issue"] = result["form_issues"][0] = "step 1 (check_combo 'List'): COMBOBOX inspection was not verified"
        record["combo_inspection"] = dict(read_only_verified=False)
        publish(window)
        self.assertEqual(self.status()["tests"], "passed")

    def check_failed_table_change(self, kind, wanted):
        _, result, publish = self.expected_form_failure("result", parameters="steps=[{" + kind + "=true}]")
        before = dict(returned=True, complete=True, diagnostics=[], messages=[], row=1, rows=2)
        after = dict(before)
        action = dict(returned=True, key="Insert" if kind == "add_row" else "Delete")
        record = dict(index=1, kind=kind, target=kind, status="failed", form_open=True, before=before,
                      calls=[before, after], action=action)
        result["steps"] = [record]

        def save(reason):
            record["issue"] = f"step 1 ({kind}): {reason}"
            result["form_issues"] = [record["issue"]]
            record["round_trip"] = dict(after, calls=2)
            publish(dict(found=True, steps=[record]))

        issue = f"the table has 2 rows, expected {wanted}"
        save(issue)
        self.assertEqual(self.status()["tests"], "passed")
        after["rows"] = wanted
        for reason, change in (("1C refused: " + SECRET, dict(table_error=SECRET)),
                               ("the step's messages were not saved completely", dict(complete=False))):
            with self.subTest(reason=reason), patch.dict(after, change):
                save(reason)
                self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(record, form_open=False):
            save("the form closed")
            self.assertEqual(self.status()["tests"], "passed")
        save(issue)
        with self.subTest(case="matched"):
            self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
        record["before"] = dict(before, rows=3)
        save(issue)
        with self.subTest(case="first reply"):
            self.status(code="invalid_report")
        record["before"] = before
        del record["calls"], record["round_trip"]
        record["issue"] = result["form_issues"][0] = f"step 1 ({kind}): {SECRET}"
        record["action"] = dict(returned=False, refused=SECRET)
        publish(dict(found=True, steps=[record]))
        self.assertEqual(self.status()["tests"], "passed")

    def test_failed_add_row_must_agree_with_counts(self):
        self.check_failed_table_change("add_row", 3)

    def test_failed_delete_row_must_agree_with_counts(self):
        self.check_failed_table_change("delete_row", 1)

    def test_resume_audit_failed_readbacks_match_observations(self):
        steps = ('[{click="Start"},{check="Field",text="Ready"},{check="Flag",checked=false},'
                 '{row=1},{rows=2},{total="Sum",text="42"},{inspect_combo="List"},{cell="Qty",text="2"}]')
        _, result, publish = self.expected_form_failure("result", parameters="steps=" + steps)
        trip = dict(returned=True, complete=True, diagnostics=[])
        records = result["steps"] = []
        cases = (
            ("click", "Start", dict(action=dict(returned=True)), dict(form_open=False)),
            ("check", "Field", dict(state=dict(text=" Ready ")), dict(state=dict(text=SECRET))),
            ("check", "Flag", dict(state=dict(checked=False)), dict(state=dict(checked=True))),
            ("row", 1, dict(round_trip=dict(trip, rows=2, row=1)), dict(row_focus_missing=True)),
            ("rows", 2, dict(round_trip=dict(trip, rows=2, row=1)), dict(round_trip=dict(trip, rows=1, row=1))),
            ("total", "Sum", dict(round_trip=dict(trip, total=" 42 ")), dict(round_trip=dict(trip, total="41"))),
            ("inspect_combo", "List", dict(combo_inspection=dict(read_only_verified=True, items=[])),
             dict(combo_inspection=dict(read_only_verified=False))),
            ("cell", "Qty", dict(action=dict(returned=True, committed=True)),
             dict(action=dict(returned=True, committed=False))),
        )
        for index, (kind, target, good, bad) in enumerate(cases, 1):
            record = dict(index=index, kind=kind, target=target, status="failed", issue=SECRET,
                          form_open=True, round_trip=trip) | good
            result["form_issues"] = [SECRET]
            with self.subTest(index=index, kind=kind):
                records.append(record | bad)
                publish(dict(found=True, steps=records))
                self.assertEqual(self.status()["tests"], "passed")
                records[-1] = record
                publish(dict(found=True, steps=records))
                self.status(code="invalid_report")
            records[-1] = dict(record, status="passed", issue=None)

    def test_resume_audit_failure_returning_from_child_after_successful_read(self):
        # A failure *after* the final assertion is saved on both steps.
        declarations = [dict(journal_children=True, browse=True), dict(tab="Page"), dict(value="Name", text="42")]
        trip = dict(returned=True, complete=True, diagnostics=[])
        opening = dict(index=1, kind="journal_children", target="journal_children", status="passed", issue=None,
                       viewing_return=dict(issue=SECRET))
        tab = dict(index=2, kind="tab", target="Page", status="passed", issue=None, tab_verified=True, round_trip=trip)
        last = dict(index=3, kind="value", target="Name", status="failed", form_open=True,
                    issue="; subordinate return: " + SECRET, round_trip=dict(trip, value="42"))
        records = [opening, tab, last]
        run_status77._check_steps(declarations, records, failed=True)
        opening["viewing_return"]["issue"] = "different"
        with self.assertRaises(project_status77.ConnectionBlocked) as caught:
            run_status77._check_steps(declarations, records, failed=True)
        self.assertEqual(caught.exception.code, "invalid_report")

    def test_resume_audit_missing_controls_in_linked_window(self):
        report, opened, publish = self.expected_form_failure("open")
        form = opened["form"] = dict(found=True, units=dict(consistent=True))
        window = dict(form, controls=[dict(id=4153, text=SECRET)])
        path = self.folder / "form" / "description.json"
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, dict(controls=[{"id": i, "class": "BUTTON", "caption": SECRET}
                                         for i in (4152, 4153, 4154)]))
        opened["form_issues"] = ["controls missing: 4152, 4154"]
        publish(window, path)
        self.assertEqual(self.status()["tests"], "passed")
        for ids in ("4153", "4152, 4153, 4154", "4152", "4152, 4152", "4154, 4152", SECRET):
            with self.subTest(ids=ids):
                opened["form_issues"] = ["controls missing: " + ids]
                publish(window, path)
                self.status(code="invalid_report")
        legacy_report(report)
        del report["comparison"]
        opened["form_issues"] = ["controls missing: 4153"]
        publish(window)
        self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))

    def test_resume_audit_layout_maps_record_ids_to_window_ids(self):
        _, opened, publish = self.expected_form_failure("open")
        form = opened["form"] = dict(found=True, units=dict(consistent=True))
        controls = [dict(id=4156, text=SECRET), dict(id=4679), dict(id=4152, text=SECRET)]
        window = dict(form, controls=controls)
        path = self.folder / "form" / "description.json"
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, dict(browser=dict(position=1, columns=2), controls=[
            {"id": 42, "class": "BUTTON", "caption": "OK"},
            {"id": 43, "class": "SysTreeView32"},
            {"id": 44, "class": "STATIC", "caption": "Label", "formula": "x"}]))
        opened["form_issues"] = [f"control 42 (BUTTON) shows {SECRET!r}, described 'OK'"]
        publish(window, path)
        self.assertEqual(self.status()["tests"], "passed")
        controls[0]["text"] = "OK"
        publish(window, path)
        self.status(code="invalid_report")
        controls.pop(1)
        opened["form_issues"] = ["controls missing: 4679"]
        publish(window, path)
        self.assertEqual(self.status()["tests"], "passed")
        opened["form_issues"] = ["controls missing: 43"]
        publish(window, path)
        self.status(code="invalid_report")

    def test_resume_audit_result_without_requested_actions(self):
        report, result, publish = self.expected_form_failure("result")
        closed = "the form was not closed"
        window = dict(found=True, actions_requested=[], click_requested=None)
        result["form_issues"] = [closed]
        publish(window)
        self.assertEqual(self.status()["tests"], "passed")
        for issues in (["button 42 not found"], [closed, "field 20 not found"], [SECRET], [closed, closed]):
            with self.subTest(issues=issues):
                result["form_issues"] = issues
                publish(window)
                self.status(code="invalid_report")
        result["form_issues"] = [closed]
        publish(dict(window, click_requested=42))
        self.assertEqual(self.status(code="invalid_report"), self.independent(code="invalid_report"))
        del result["form_issues"]
        result["diagnostics"] = report["stages"][-1]["tests"][0]["diagnostics"] = [dict(message=SECRET)]
        publish(window)
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_stop_open_requires_consistent_issues(self):
        write_project(self.root, project_id=SECRET, tests=(("open", "failed"),))
        form = dict(found=True, units=dict(consistent=True))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        opened = ops[1]
        opened.update(status="failed", form=form, form_issues=[])
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        row = report["stages"][-1]["tests"][0]
        self.start()
        for issues in ([], [None], [""], ["the form did not open visibly: open-return 0"],
                       ["form window not found: missing"], ["positions do not follow one mapping: max residual 7"]):
            with self.subTest(issues=issues):
                opened["form_issues"] = issues
                self.link_window(report, protocol, save, form)
                self.status(code="invalid_report")
        opened["value"] = row["value"] = "0"
        opened["form_issues"] = ["the form did not open visibly: open-return 0"]
        self.link_window(report, protocol, save, form)
        self.assertEqual(self.status()["tests"], "passed")
        del opened["form_issues"], opened["form"]
        save()
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_stop_actions_without_steps(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nclick_id=42\n')
        click = dict(record_id=42, action="click", found=True, returned=True, button=dict(inside_client=True))
        missing = dict(record_id=42, action="click", found=False, requested=False)
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        result = dict(name="result", status="failed", diagnostics=[], value="clicked:1")
        report, protocol, save = self.native_records(base_scenario(operations=ops + [result]),
                                                     configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        row = report["stages"][-1]["tests"][0]
        self.start()
        closed = "the form was not closed"
        absent = "button 42 not found"
        handler = "the handler did not run exactly once: []"
        for label, outcome, observed, value, issues, valid in (
                ("close", click, click, "clicked:1", [closed], True),
                ("handler", click, click, None, [handler], True),
                ("missing", missing, missing, None, [absent, handler], True),
                ("invented", click, click, "clicked:1", [absent], False),
                ("window", missing, click, None, [absent, handler], False),
                ("protocol", click, missing, "clicked:1", [closed], False),
                ("invented handler", click, click, "clicked:1", [handler], False),
                ("omitted handler", missing, missing, None, [absent], False)):
            with self.subTest(case=label):
                result.update(actions=[outcome], click=outcome, value=value, form_issues=issues)
                row["value"] = value
                self.link_window(report, protocol, save, dict(found=True, actions=[observed], click=observed))
                if valid:
                    self.assertEqual(self.status()["tests"], "passed")
                else:
                    self.status(code="invalid_report")

    def test_resume_stop_actions_after_failed_send(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nactions="type:20=test,click:42"\n')
        field = dict(record_id=20, action="type", found=True, requested=True, returned=False,
                     message="WM_CHAR", text="test", characters_sent=2)
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        issues = ["WM_CHAR to field 20 did not return", "the handler did not run exactly once: []"]
        result = dict(name="result", status="failed", diagnostics=[], value=None, form_issues=issues,
                      actions=[field, dict(record_id=42)], click={})
        report, protocol, save = self.native_records(base_scenario(operations=ops + [result]),
                                                     configuration=True, runtime="forms")
        window = dict(found=True, actions=[field], click_requested=42)
        self.link_window(report, protocol, save, window)
        self.assertEqual(self.status()["tests"], "passed")
        for change in (dict(characters_sent=4), dict(text=SECRET), dict(returned=True)):
            with self.subTest(fields=list(change)), patch.dict(field, change):
                self.link_window(report, protocol, save, window)
                self.status(code="invalid_report")
        self.link_window(report, protocol, save, dict(window, click_requested=43))
        self.status(code="invalid_report")

    def test_resume_bound_expected_failure_without_steps(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"),))
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        result = dict(name="result", status="failed", diagnostics=[], value=None,
                      form_issues=["the form was not closed"])
        ops.append(result)
        report, _, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        for bad in ([], [None], [""], ["  "], SECRET, None):
            with self.subTest(issues=bad):
                result["form_issues"] = bad
                save()
                self.status(code="invalid_report")
        # A controller error can end the command before any inspection.
        del result["form_issues"]
        result["diagnostics"] = report["stages"][-1]["tests"][0]["diagnostics"] = [dict(message=SECRET)]
        save()
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_bound_expected_form_failure(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{click="Start"},{message="done"}]\n')
        trip = dict(returned=True, complete=True, diagnostics=[], messages=["done"])
        failed = dict(index=1, kind="click", target="Start", status="failed", issue=SECRET,
                      action=dict(returned=False))
        good = dict(failed, status="passed", issue=None, action=dict(returned=True), round_trip=trip)
        done = dict(index=2, kind="message", target="done", status="passed", issue=None, round_trip=trip)
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        result = dict(name="result", status="failed", diagnostics=[], value=None, steps=[failed], form_issues=[SECRET])
        ops.append(result)
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")

        def publish(records, issues, window=None):
            result.update(steps=records, form_issues=issues)
            self.link_window(report, protocol, save, dict(found=True, steps=records if window is None else window))

        # A failing step stops the watcher. A failure to close can also
        # reject a scenario in which all individual steps succeeded.
        for records, issues in (([failed], [SECRET]), ([good, done], ["the form was not closed"]),
                                ([good], ["only 1 of 2 steps ran"])):
            publish(records, issues)
            self.assertEqual(self.status()["tests"], "passed")
        for name, records, issues, window in (
                ("other window", [failed], [SECRET], [good, done]),
                ("empty issues", [good, done], [], None),
                ("invented issue", [good, done], [SECRET], None),
                ("different issue", [failed], ["unrelated"], None),
                ("failed without issue", [dict(failed, issue=None)], [SECRET], None),
                ("continued after failure", [failed, done], [SECRET], None),
                ("other target", [dict(failed, target=SECRET)], [SECRET], None)):
            with self.subTest(case=name):
                publish(records, issues, window)
                self.status(code="invalid_report")

    def test_resume_bound_menu_selection_and_frame(self):
        items = [dict(text=text, separator=not text, enabled=True, submenu=False, highlighted=False)
                 for text in ("One", "", SECRET)]
        action = dict(returned=True, menu_closed=True, menu_items=items, selected_index=2,
                      opened_frame=dict(text="Report *"))
        menu = dict(kind="menu", target="Print", action=action,
                    round_trip=dict(returned=True, complete=True, diagnostics=[]))
        report, publish = self.linked_steps(
            f'{{menu="Print",items=["One","{SECRET}"],item="{SECRET}",opens="Report *"}}', [menu])
        for label, origin, change in (
                ("wrong item", action, dict(selected_index=0)),
                ("separator", action, dict(selected_index=1)),
                ("type", action, dict(selected_index=2.0)),
                ("disabled", items[2], dict(enabled=False)),
                ("submenu", items[2], dict(submenu=True)),
                ("ambiguous", items[0], dict(text=SECRET)),
                ("other titles", items[0], dict(text="New")),
                ("frame", action, dict(opened_frame=dict(text="Report"))),
                ("click", action, dict(found=False))):
            with self.subTest(case=label):
                with patch.dict(origin, change):
                    publish()
                self.status(code="invalid_report")
        del action["selected_index"]
        publish()
        with self.subTest(case="missing selection"):
            self.status(code="invalid_report")
        legacy_report(report)
        del action["menu_items"]
        publish()
        self.assertEqual(self.status()["result"], "passed")

    def test_resume_bound_menu_escape_and_dialog_click(self):
        trip = dict(returned=True, complete=True, diagnostics=[])
        action = dict(returned=True, menu_closed=True, menu_items=[
            dict(text="One", enabled=False, separator=False, submenu=False)])
        click = dict(returned=True, requested=True, identity_rechecked=True, found=True, message="BM_CLICK")
        dialog = dict(kind="dialog", target="Confirm", window={}, answer=dict(requested=True),
                      action=dict(returned=True), round_trip=trip)
        records = [dict(kind="menu", target="List", action=action, round_trip=trip),
                   dict(kind="click", target="Start", action=click, modal={}), dialog]
        _, publish = self.linked_steps('{menu="List",items=["One"]},{click="Start"},'
                                      '{dialog="Confirm",button="OK"}', records)
        for label, origin, change in (("escape", action, dict(selected_index=0)),
                                      ("first", click, dict(requested=False)),
                                      ("last", dialog["action"], dict(found=False))):
            with self.subTest(case=label):
                with patch.dict(origin, change):
                    publish()
                self.status(code="invalid_report")

    def test_resume_bound_click_and_resolved_steps(self):
        click = dict(returned=True, requested=True, found=True, identity_rechecked=True, message="BM_CLICK")
        resolved = dict(index=1, kind="click", target="Start", record_id=42, element_class="BUTTON")
        record = dict(resolved, action=click, round_trip=dict(returned=True, complete=True, diagnostics=[]))
        report, protocol, save = self.form_records('{click="Start"}', [record])
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        path = self.folder / "form" / "steps.json"
        path.parent.mkdir(exist_ok=True)

        def publish(steps):
            atomic_json(path, steps)
            self.link_window(report, protocol, save, dict(found=True, steps=[record]), extra=[path])

        publish([resolved])
        self.assertEqual(self.status()["freshness"], "inputs_match")
        for key in ("found", "requested", "identity_rechecked"):
            with self.subTest(key=key):
                with patch.dict(click, {key: False}):
                    publish([resolved])
                self.status(code="invalid_report")
        for step in (dict(record_id=43), dict(record_id=42.0), dict(kind="input"), dict(index=True),
                     dict(target=SECRET), dict(element_class="CHECKBOX")):
            with self.subTest(field=next(iter(step))):
                publish([resolved | step])
                self.status(code="invalid_report")
        for steps in ([], [resolved, resolved], {"steps": [resolved]}):
            with self.subTest(count=len(steps)):
                publish(steps)
                self.status(code="invalid_report")
        legacy_report(report)
        click.clear()
        click["returned"] = True
        publish([resolved])
        self.assertEqual(self.status()["tests"], "passed")
        publish([dict(resolved, record_id=1)])
        self.status(code="invalid_report")

    def form_records(self, declarations, records, *, fixture=False):
        tests = [("result", "passed")]
        if fixture:
            tests.append(("verify", "passed"))
        write_project(self.root, project_id=SECRET, tests=tests)
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write(f'[platform.parameters]\nsteps=[{declarations}]\n')
            if fixture:
                stream.write('fixture_mode="existing"\nform_object="Документ.Выписка"\n'
                             'fixture_setup="synthetic"\nfixture_verify="synthetic"\n')
        for index, record in enumerate(records, 1):
            record.update(index=index, status="passed", issue=None)
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        ops.append(dict(name="result", status="passed", diagnostics=[], value=None, steps=records, form_issues=[]))
        if fixture:
            ops.append(dict(name="verify", status="passed", diagnostics=[], value=SECRET))
        return self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")

    def form_scenario(self, declarations, records):
        _, _, save = self.form_records(declarations, records)
        self.assertEqual(self.status()["result"], "passed")
        return save

    def linked_steps(self, declarations, records, *, fixture=False):
        report, protocol, save = self.form_records(declarations, records, fixture=fixture)
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")

        def publish():
            self.link_window(report, protocol, save, dict(found=True, steps=records))

        publish()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        return report, publish

    def test_forms_controller_value_action_and_pending_messages(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        records = [dict(kind="click", target="Start", action=dict(returned=True),
                        round_trip=dict(trip, messages=["  ready "])),
                   dict(kind="value", target="Name", round_trip=dict(trip, value=" 42 ", messages=["second"])),
                   dict(kind="message", target="ready", round_trip=trip),
                   dict(kind="message", target="second", round_trip=trip),
                   dict(kind="click", target="Next", action=dict(returned=True), round_trip=trip),
                   dict(kind="no_message", target="ready", round_trip=trip)]
        save = self.form_scenario('{click="Start"},{value="Name",text="42"},{message="ready"},'
                                  '{message="second"},{click="Next"},{no_message="ready"}', records)
        for index, change in ((1, dict(round_trip=dict(trip, value="99", messages=["second"]))),
                              (1, dict(round_trip=dict(records[1]["round_trip"], value_error=SECRET))),
                              (1, dict(round_trip=trip)), (1, {}), (0, dict(action=dict(returned=False))),
                              (0, dict(round_trip=trip)), (4, dict(round_trip=dict(trip, messages=["ready"])))):
            with self.subTest(index=index, change=change):
                original = records[index]
                records[index] = dict(original, **change)
                if not change:
                    del records[index]["round_trip"]
                save()
                records[index] = original
                self.status(code="invalid_report")

    def test_forms_controller_closing_action_needs_closed_window(self):
        step = dict(kind="click", target="Close", action=dict(returned=True), form_open=False,
                    round_trip=dict(returned=True, complete=True, diagnostics=[], messages=[]))
        save = self.form_scenario('{click="Close",closes=true}', [step])
        del step["form_open"]
        save()
        self.status(code="invalid_report")

    def test_forms_controller_single_message(self):
        _, ops, save = self.form_step_records()
        trip = ops[-1]["steps"][0]["round_trip"]
        for messages in ([], [SECRET], ["prefix synthetic"]):
            with self.subTest(messages=messages):
                trip["messages"] = messages
                save()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_forms_controller_fields_and_table(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        records = [dict(kind="check", target="Field", state=dict(enabled=True), round_trip=trip),
                   dict(kind="check_combo", target="List", round_trip=trip,
                        combo_inspection=dict(read_only_verified=True, items=["item"])),
                   dict(kind="row", target=2, round_trip=dict(trip, rows=2, row=2)),
                   dict(kind="rows", target=2, round_trip=dict(trip, rows=2, row=2)),
                   dict(kind="total", target="Sum", round_trip=dict(trip, total=" 42 "))]
        save = self.form_scenario('{check="Field",enabled=true},{check_combo="List",items=["item"]},'
                                  '{row=2},{rows=2},{total="Sum",text="42"}', records)
        for index, change in enumerate((dict(state=dict(enabled=False)),
                                        dict(combo_inspection=dict(read_only_verified=True, items=[SECRET])),
                                        dict(round_trip=dict(trip, row=1, rows=2)),
                                        dict(round_trip=dict(trip, row=2, rows=3)),
                                        dict(round_trip=dict(trip, total="99")))):
            with self.subTest(index=index):
                original = records[index]
                records[index] = dict(original, **change)
                save()
                records[index] = original
                self.status(code="invalid_report")

    def check_combo_snapshot(self, kind):
        inspection = dict(items=["", SECRET, SECRET], selected_index=1, selected_text=SECRET,
                          visible=False, enabled=True, read_only_verified=True)
        record = dict(kind=kind, target="List", record_id=42, window_id=4152, element_class="COMBOBOX",
                      combo_inspection=inspection, round_trip=dict(returned=True, complete=True, diagnostics=[]))
        declaration = {kind: "List"}
        if kind == "check_combo":
            declaration["items"] = inspection["items"]
            record["combo_comparison"] = dict(matches=True, expected_count=3, actual_count=3, first_difference=None)
        step = "{" + ",".join(f"{k}={json.dumps(v)}" for k, v in declaration.items()) + "}"
        report, protocol, save = self.form_records(step, [record])
        report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")
        path = self.folder / "form" / "combo-step-0001.json"
        path.parent.mkdir(exist_ok=True)
        snapshot = dict(schema_version=1, kind="combobox_inspection", step_index=1,
                        target="List", record_id=42, window_id=4152, **inspection)

        def publish(*, payload=None, link=None, missing=False, unlinked=False):
            atomic_json(path, snapshot if payload is None else payload)
            ref = dict(path="form/combo-step-0001.json", size=path.stat().st_size,
                       sha256=sha256_bytes(path.read_bytes()), complete=True, schema_version=1)
            record["inspection_file"] = ref if link is None else ref | link
            if missing:
                path.unlink()
            if unlinked:
                del record["inspection_file"]
            self.link_window(report, protocol, save, dict(found=True, steps=[record]),
                             extra=() if missing else (path,))

        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            publish()
            data = self.status()
            self.assertEqual((data["result"], data["freshness"]), ("passed", "unknown" if legacy else "inputs_match"))
            for change in (dict(sha256="0" * 64), dict(size=0), dict(path="form/combo-step-0002.json"),
                           dict(complete=False), dict(schema_version=True), dict(run_id="other")):
                with self.subTest(legacy=legacy, reference=list(change)):
                    publish(link=change)
                    self.status(code="invalid_report")
            for change in (dict(items=["wrong", SECRET, SECRET]), dict(step_index=True), dict(record_id=43),
                           dict(target="Other"), dict(selected_index=2), dict(visible=True),
                           dict(kind="other"), dict(read_only_verified=1), dict(window_id=4153)):
                with self.subTest(legacy=legacy, snapshot=list(change)):
                    publish(payload=snapshot | change)
                    self.status(code="invalid_report")
            with self.subTest(legacy=legacy, missing=True):
                publish(missing=True)
                self.status(code="invalid_report")
        publish(unlinked=True)
        self.status(code="invalid_report")
        for selected in (None, 0):
            with patch.dict(inspection, selected_index=selected, selected_text=None if selected is None else ""):
                publish(payload=snapshot | inspection)
                self.assertEqual(self.status()["tests"], "passed")
        with patch.dict(inspection, selected_text="different"):
            publish(payload=snapshot | inspection)
            self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_resume_audit_check_combo_snapshot(self):
        self.check_combo_snapshot("check_combo")

    def test_resume_audit_inspect_combo_snapshot(self):
        self.check_combo_snapshot("inspect_combo")

    def test_resume_audit_dialog_window_and_button(self):
        ok = dict(hwnd=11, id=1, text="&OK")
        cancel = dict(hwnd=12, id=2, text="Отмена")
        controls = [dict(ok, parent=10, **{"class": "Button"}, style=1),
                    dict(cancel, parent=10, **{"class": "BUTTON"}),
                    {"class": "button", "text": "OK", "style": 3},
                    {"class": "STATIC", "text": "  Save\r\n changes? "}]
        modal = dict(hwnd=10, text="Title", children=controls)
        answer = dict(requested=True, button=ok)
        records = [dict(kind="click", target="Start", modal=modal),
                   dict(kind="dialog", target="Save changes?", window=modal, answer=answer,
                        action=dict(returned=True), round_trip=dict(returned=True, complete=True, diagnostics=[]))]
        report, publish = self.linked_steps('{click="Start"},{dialog="Save changes?",button="ОК"}', records)
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            for title, message in (("Title", "Save\n changes?"), ("Save changes?", "Other")):
                modal["text"], controls[-1]["text"] = title, message
                publish()
                self.assertEqual(self.status()["result"], "passed")
            for label, obj, change in (
                    ("different window", modal, dict(text="Other")),
                    ("opposite button", answer, dict(button=cancel)),
                    ("wrong handle", answer, dict(button=dict(ok, hwnd=12))),
                    ("wrong id", answer, dict(button=dict(ok, id=2))),
                    ("ambiguous", modal, dict(children=[*controls, {"class": "button", "text": "ок"}])),
                    ("hidden", controls[0], dict(visible=False)),
                    ("nested", controls[0], dict(parent=12)),
                    ("other action", answer, dict(key="Escape"))):
                with self.subTest(legacy=legacy, label=label), patch.dict(obj, change):
                    publish()
                    self.status(code="invalid_report")

    def test_resume_dialog_field_and_escape(self):
        field = {"class": "BMasked", "hwnd": 11, "parent": 10}
        editor = {"class": "Edit", "hwnd": 12, "parent": 11, "id": 3}
        button = {"class": "Button", "hwnd": 13, "parent": 10, "id": 1, "text": "Yes"}
        modal = {"class": "#32770", "hwnd": 10, "text": "Prompt", "children": [field, editor, button]}
        answer = dict(requested=True, field=dict(hwnd=12, id=3, **{"class": "Edit"}),
                      text=SECRET, button=dict(hwnd=13, id=1, text="Yes"))
        escape = dict(requested=True, dialog_closed=True, dialog=10, key="Escape",
                      input=dict(typed=True, text_after=SECRET))
        records = [dict(kind="click", target="Start", modal=modal),
                   dict(kind="dialog", target="Prompt", window=modal, answer=answer, modal=modal),
                   dict(kind="dialog", target="Prompt", window=modal, answer=escape,
                        action=dict(returned=True), round_trip=dict(returned=True, complete=True, diagnostics=[]))]
        _, publish = self.linked_steps(f'{{click="Start"}},{{dialog="Prompt",text="{SECRET}"}},'
                                       f'{{dialog="Prompt",key="Escape",text="{SECRET}"}}', records)
        for obj, change in ((answer, dict(text="other")), (answer["field"], dict(hwnd=11)),
                            (escape, dict(dialog=11)), (escape["input"], dict(typed=False)),
                            (modal, dict(children=[field, editor, button, dict(field, hwnd=14)]))):
            with self.subTest(change=list(change)), patch.dict(obj, change):
                publish()
                self.status(code="invalid_report")

    def test_forms_step_identity_and_dialog_chain(self):
        trip = dict(returned=True, complete=True, diagnostics=[])
        action = dict(returned=True)
        records = [dict(kind="click", target="Start", modal={}),
                   dict(kind="dialog", target="Prompt", key="Escape", window={}, action=action,
                        answer=dict(requested=True, key="Escape", dialog_closed=True), round_trip=trip),
                   dict(kind="value", target="Name", row=1, round_trip=dict(trip, value="ok")),
                   dict(kind="key", target="Down", action=action, round_trip=trip),
                   dict(kind="close_form", target="close_form", closes=True, form_open=False,
                        action=action, round_trip=trip)]
        save = self.form_scenario('{click="Start"},{dialog="Prompt",key="Escape"},'
                                  '{value="Name",row=1,text="ok"},{key="down"},{close_form=true,closes=true}', records)
        for index, change in ((0, dict(action={"refused": SECRET})), (1, dict(kind="key", target="Escape")),
                              (2, dict(kind="row", target=1)), (3, dict(round_trip=dict(trip, complete=False))),
                              (4, dict(form_open=True))):
            with self.subTest(index=index):
                original = records[index]
                records[index] = dict(original, **change)
                save()
                records[index] = original
                self.status(code="invalid_report")

    def test_forms_controller_deferred_modal_reply(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        records = [dict(kind="click", target="Start", modal={}, action=dict(returned=False)),
                   dict(kind="dialog", target="First", window={}, answer=dict(requested=True), modal={}),
                   dict(kind="dialog", target="Last", window={}, answer=dict(requested=True),
                        action=dict(returned=True), round_trip=dict(trip, messages=["done"])),
                   dict(kind="message", target="done", round_trip=trip)]
        save = self.form_scenario('{click="Start"},{dialog="First",button="Yes"},'
                                  '{dialog="Last",button="OK"},{message="done"}', records)
        for index, change in ((1, dict(answer=dict(requested=False))), (1, dict(window=None)),
                              (2, dict(action=dict(returned=False))), (2, dict(round_trip=trip)),
                              (2, dict(modal={}, round_trip=None))):
            with self.subTest(index=index, change=change):
                original = records[index]
                records[index] = dict(original, **change)
                save()
                records[index] = original
                self.status(code="invalid_report")

    def test_controller_proof_calls_must_agree_with_summary(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=["ready"])
        click = dict(kind="click", target="Start", action=dict(returned=True),
                     calls=[dict(trip, number=1)], round_trip=dict(trip, calls=1))
        message = dict(kind="message", target="ready", round_trip=dict(trip, messages=[]))
        save = self.form_scenario('{click="Start"},{message="ready"}', [click, message])
        for change in (dict(returned=False), dict(complete=False), dict(diagnostics=[dict(message=SECRET)]),
                       dict(messages=[]), dict(error=SECRET), dict(value="99")):
            with self.subTest(change=change):
                click["calls"] = [dict(trip, number=1) | change]
                save()
                self.status(code="invalid_report")
        for calls in ([], [trip, trip], None):
            with self.subTest(calls=calls):
                click["calls"] = calls
                save()
                self.status(code="invalid_report")

    def test_resume_reopen_checks_the_closing_call_before_merge(self):
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        closing = dict(trip, number=2, reopen_close="1")
        opened = dict(trip, reopen_return="1", reopen_same="1")
        step = dict(kind="reopen", target="reopen", closed_before_reopen=True, reopened=dict(found=True),
                    calls=[closing, dict(opened, number=1002)], round_trip=dict(opened, calls=2))
        save = self.form_scenario('{no_message="ignored"},{reopen=true}',
                                  [dict(kind="no_message", target="ignored", round_trip=trip), step])
        for first in (dict(closing, reopen_close="0"), dict(closing, reopen_error=SECRET), dict(trip, number=2)):
            with self.subTest(fields=list(first)):
                step["calls"][0] = first
                save()
                self.status(code="invalid_report")
        # An already closed form skips the close call.
        step["calls"].pop(0)
        step["round_trip"]["calls"] = 1
        save()
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_reopen_requires_previous_windows_to_be_gone(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        opened = dict(trip, reopen_return="1", reopen_same="1")
        snapshot = dict(windows=[dict(hwnd=10, exists=False), dict(hwnd=11, exists=False)], open=False)
        step = dict(kind="reopen", target="reopen", before_reopen=snapshot, closed_before_reopen=True,
                    reopened=dict(found=True), calls=[dict(trip, number=2, reopen_close="1"), dict(opened, number=1002)],
                    round_trip=dict(opened, calls=2))
        report, publish = self.linked_steps('{no_message="ignored"},{reopen=true}',
                                            [dict(kind="no_message", target="ignored", round_trip=trip), step])
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
                step["calls"].pop(0)
                step["round_trip"]["calls"] = 1
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            for evidence in (dict(windows=[dict(exists=True, ws_visible=False)], open=False),
                             dict(windows=[dict(exists=False), dict(exists=True)]),
                             dict(windows=[dict(exists=0)]), dict(windows=[]), dict(snapshot, open=True)):
                with self.subTest(legacy=legacy, evidence=evidence):
                    step["before_reopen"] = evidence
                    publish()
                    step["before_reopen"] = snapshot
                    self.status(code="invalid_report")

    def test_resume_choose_after_insert_checks_controller_and_window(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        table = dict(trip, row=2, rows=2, column="ref")
        window = dict(frame=dict(hwnd=42))
        insert = dict(kind="add_row", target="add_row", before=dict(trip, rows=1),
                      action=dict(returned=True, pending_choice=window), round_trip=table)
        action = dict(returned=True, choice=True, preopened=True, choice_window=window, choice_current=SECRET,
                      choice_verified=True, choice_checked=True, choice_closed=True, choice_value=SECRET, editor=None)
        first = dict(table, number=-25)
        final = dict(trip, choice_result=1, choice_value=SECRET)
        calls = [first, dict(trip, number=-21, choice_hwnd=42), dict(trip, number=-22),
                 dict(trip, number=-23, choice_ready=1, choice_current=SECRET),
                 dict(trip, number=1002), dict(final, number=-24)]
        step = dict(kind="choose", target="Product", column="Ref", before=first, action=action, calls=calls,
                    round_trip=dict(final, calls=len(calls)))
        report, publish = self.linked_steps('{add_row=true},{choose="Product",text="item"}', [insert, step])
        self.assert_read_only()
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            for origin, key, value in ((first, "column", "Other"), (calls[1], "choice_hwnd", 99),
                                       (calls[2], "table_error", SECRET), (calls[3], "choice_ready", 0),
                                       (calls[3], "choice_ready", True), (calls[3], "choice_current", "other"),
                                       (action, "choice_checked", False), (action, "choice_closed", False),
                                       (action, "choice_value", "other"), (action, "choice_verified", False)):
                with self.subTest(legacy=legacy, key=key, value=value):
                    with patch.dict(origin, {key: value}):
                        publish()
                    self.status(code="invalid_report")
            for value in (0, True, None):
                with self.subTest(legacy=legacy, choice_result=value):
                    with (patch.dict(calls[-1], choice_result=value),
                          patch.dict(step["round_trip"], choice_result=value)):
                        publish()
                    self.status(code="invalid_report")
            self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_resume_choose_with_dialog_checks_the_entire_chain(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        first = dict(trip, number=1, column="Previous")
        action = dict(returned=True, choice=True, choice_verified=True, choice_closed=True,
                      choice_window=dict(frame=dict(hwnd=17)))
        calls = [first, dict(trip, number=1001), dict(trip, number=-11, choice_hwnd=17),
                 dict(trip, number=-12), dict(trip, number=-13, choice_ready=1)]
        step = dict(kind="choose", target="Name", column="Ref", before=first, action=action, calls=calls, modal={})
        final = dict(trip, choice_result=1)
        dialog = dict(kind="dialog", target="Confirm", answer=dict(requested=True), action=dict(action), window={},
                      calls=[dict(trip, number=2), dict(final, number=-14)], round_trip=dict(final, calls=7))
        _, publish = self.linked_steps('{choose="Name",cancel=true},{dialog="Confirm",button="OK"}', [step, dialog])
        self.assertEqual(self.status()["tests"], "passed")
        for source, field in ((action, "choice_closed"), (dialog["action"], "choice_closed"),
                              (calls[-1], "choice_ready")):
            with self.subTest(field=field):
                with patch.dict(source, {field: False}):
                    publish()
                self.status(code="invalid_report")
        with (patch.dict(dialog["calls"][-1], choice_result=0), patch.dict(dialog["round_trip"], choice_result=0)):
            publish()
        self.status(code="invalid_report")

    def choice_in_row(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        table = dict(trip, row=2, rows=3, column="ref")
        selection = dict(popup_closed=True, key=dict(returned=True))
        action = dict(returned=True, choice=True, choice_verified=True, choice_closed=True,
                      choice_window=dict(frame=dict(hwnd=42)), catalog_selection=selection)
        final = dict(table, choice_result=1)
        calls = [dict(table, number=n) for n in (1, 1001, 2001)]
        calls.extend([dict(trip, number=-11, choice_hwnd=42), dict(trip, number=-12),
                      dict(trip, number=-13, choice_ready=1), dict(trip, number=3001), dict(final, number=-14)])
        return dict(kind="choose", target="Product", column="Ref", before=calls[0], action=action,
                    calls=calls, round_trip=dict(final, calls=len(calls)))

    def check_choice_intent(self, cancel):
        step = self.choice_in_row()
        action = step["action"]
        action["focus_before"] = dict(hwnd=103)
        action["open_key"] = dict(key="F4", vk=0x73, hwnd=103, returned=True)
        action["choice_window"]["list"] = dict(hwnd=101)
        selection = action["catalog_selection"]
        selection["popup"] = dict(list=dict(hwnd=102), row=2)
        selection["key"].update(key="Enter", vk=13, hwnd=102)
        step.update({"cancel": True} if cancel else {"text": SECRET})
        action.update(key="Escape" if cancel else "Enter", vk=27 if cancel else 13, hwnd=101)
        intent = "cancel=true" if cancel else f'text="{SECRET}"'
        report, publish = self.linked_steps('{choose="Product",catalog="Products",catalog_caption="Items",'
                                            'row=2,' + intent + '}', [step], fixture=True)
        self.start()
        opposite = dict(key="Enter", vk=13) if cancel else dict(key="Escape", vk=27)
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            publish()
            data = self.status()
            self.assertEqual((data["result"], data["tests"]), ("passed", "passed"))
            self.assertEqual(data["freshness"], "unknown" if legacy else "inputs_match")
            for label, origin, change in (
                    ("step text", step, dict(text="other")),
                    ("step cancel", step, dict(cancel=not cancel)),
                    ("cancel type", step, dict(cancel=int(cancel))),
                    ("key", action, dict(key=opposite["key"])),
                    ("vk", action, dict(vk=opposite["vk"])),
                    ("item window", action, dict(hwnd=102)),
                    ("posting", action, dict(posted=False)),
                    ("opening", action["open_key"], dict(key="Enter", vk=13)),
                    ("focus", action["open_key"], dict(hwnd=101)),
                    ("catalog window", selection["key"], dict(hwnd=103)),
                    ("catalog key", selection["key"], dict(key="Escape", vk=27)),
                    ("catalog vk", selection["key"], dict(vk=27))):
                with self.subTest(legacy=legacy, field=label):
                    with patch.dict(origin, change):
                        publish()
                    self.status(code="invalid_report")
            # Recreate the opposite operation in *both* linked records.
            with self.subTest(legacy=legacy, opposite=True):
                with patch.dict(step), patch.dict(action, opposite):
                    del step["cancel" if cancel else "text"]
                    step.update({"text": SECRET} if cancel else {"cancel": True})
                    publish()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_resume_choose_selection_intent(self):
        self.check_choice_intent(cancel=False)

    def test_resume_choose_cancel_intent(self):
        self.check_choice_intent(cancel=True)

    def test_resume_choose_f4_editor_and_catalog_evidence(self):
        step = self.choice_in_row()
        step.update(row=2, column_window=4152, catalog="Products", catalog_caption="Items")
        editor = step["action"]["editor"] = dict(id=4152, visible=True, enabled=True)
        selection = step["action"]["catalog_selection"]
        selection.update(names=["Stores", "Items"], index=1, caption="Items", popup=dict(catalog_popup=True, row=2))
        report, publish = self.linked_steps('{choose="Product",catalog="Products",catalog_caption="Items",'
                                            'row=2,text="item"}', [step], fixture=True)
        self.start()
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            publish()
            data = self.status()
            self.assertEqual((data["result"], data["tests"]), ("passed", "passed"))
            self.assertEqual(data["freshness"], "unknown" if legacy else "inputs_match")
            with patch.dict(selection, names=["  iTeMs ", "Stores"], index=0, caption="  iTeMs "):
                publish()
                self.assertEqual(self.status()["result"], "passed")
            for label, origin, changes in (
                    ("editor", editor, [dict(id=4153), dict(visible=False), dict(enabled=False)]),
                    ("step", step, [dict(row=3), dict(catalog_caption="Stores"), dict(catalog="Other")]),
                    ("popup", selection["popup"], [dict(row=3)]),
                    ("controller", step["calls"][1], [dict(row=3)]),
                    ("selection", selection, [
                        dict(index=0, caption="Stores"), dict(names=[" ITEMS ", "Items"]), dict(index=5),
                        dict(index=-1), dict(index=True), dict(index=0), dict(caption=" ITEMS "),
                        dict(popup_closed=False), dict(names=["Stores", None])])):
                for change in changes:
                    with self.subTest(legacy=legacy, origin=label, change=change):
                        # Rebind the protocol and the window to the same changed step.
                        with patch.dict(origin, change):
                            publish()
                        self.status(code="invalid_report")
            # The operation request itself is part of the hashed project too.
            declared = report["inputs"]["parameters"]["steps"][0]
            with (patch.dict(declared, catalog_caption="Stores"), patch.dict(step, catalog_caption="Stores"),
                  patch.dict(selection, index=0, caption="Stores")):
                publish()
            self.status(code="invalid_report")

    def test_resume_choose_in_existing_row_checks_catalog_and_row(self):
        step = self.choice_in_row()
        calls, selection = step["calls"], step["action"]["catalog_selection"]
        _, publish = self.linked_steps('{choose="Product",catalog="Products",catalog_caption="Items",'
                                       'row=2,text="item"}', [step])
        self.assertEqual(self.status()["tests"], "passed")
        for origin, change in ((calls[0], dict(column="other")), (calls[1], dict(row=3)),
                               (calls[2], dict(state_error=SECRET)), (calls[4], dict(number=-13)),
                               (selection, dict(popup_closed=False)), (selection["key"], dict(returned=False))):
            with self.subTest(field=next(iter(change))):
                with patch.dict(origin, change):
                    publish()
                self.status(code="invalid_report")
        for change in (dict(row=1), dict(rows=2), dict(state_error=SECRET)):
            with self.subTest(field=next(iter(change))):
                with patch.dict(calls[-1], change), patch.dict(step["round_trip"], change):
                    publish()
                self.status(code="invalid_report")

    def test_resume_action_intent_in_linked_form_records(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        items = ["first", SECRET]
        select = dict(returned=True, combo=True, requested=True, text=SECRET, selected_index=1,
                      before=dict(items=items, index=0, text="first"),
                      after=dict(items=items, index=1, text=SECRET), selection_verified=True)
        field = dict(returned=True, requested=True, found=True, text=" x ", characters_sent=3)
        cell = dict(returned=True, committed=True, key="Enter", vk=13, target=51, hwnd=51,
                    typing=dict(typed=True, text="3", hwnd=51), focus_before_enter=dict(hwnd=51),
                    editor_before=dict(id=5, visible=True, enabled=True), expected_editor=5)
        key = dict(returned=True, key="Down", vk=0x28, posted=True)
        records = [dict(kind="select", target="List", text=SECRET, element_class="COMBOBOX", action=select),
                   dict(kind="input", target="Name", text=" x ", action=field),
                   dict(kind="cell", target="Qty", text="3", column_window=5, action=cell),
                   dict(kind="key", target="Down", action=key)]
        for record in records:
            record["round_trip"] = trip
        report, publish = self.linked_steps(
            f'{{select="List",text="{SECRET}"}},{{input="Name",text=" x "}},'
            '{cell="Qty",text="3"},{key="down"}', records)
        self.start()
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            for label, origin, change in (
                    ("different item", select, dict(text="first", selected_index=0, after=select["before"])),
                    ("wrong readback", select, dict(after=select["before"])),
                    ("wrong index", select, dict(selected_index=0)),
                    ("index type", select, dict(selected_index=True)),
                    ("ambiguous item", select["before"], dict(items=[SECRET, SECRET])),
                    ("item list", select["after"], dict(items=[SECRET, "first"])),
                    ("list kind", select, dict(combo=False, listbox=True)),
                    ("field", field, dict(text="x")),
                    ("field count", field, dict(characters_sent=1)),
                    ("field request", field, dict(requested=False)),
                    ("step", records[1], dict(text=SECRET)),
                    ("cell", cell["typing"], dict(typed=False)),
                    ("typed text", cell["typing"], dict(text="4")),
                    ("editor window", cell["typing"], dict(hwnd=52)),
                    ("editor id", cell["editor_before"], dict(id=6)),
                    ("enter", cell, dict(key="Escape", vk=27)),
                    ("key", key, dict(key="Escape", vk=27)),
                    ("vk", key, dict(vk=27)),
                    ("posting", key, dict(posted=False))):
                with self.subTest(legacy=legacy, field=label):
                    # Republish both the protocol and form-window.json with
                    # correct hashes. Only the action contradicts the request.
                    with patch.dict(origin, change):
                        publish()
                    self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        for record in records:
            record["action"] = dict(returned=True)
            record.pop("text", None)
        records[2]["action"]["committed"] = True
        publish()
        self.assertEqual(self.status()["tests"], "passed")

    def test_resume_action_intent_across_dialog_and_inline_steps(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        action = dict(returned=True, text="", characters_sent=1)
        field = dict(kind="input", target="Field", modal={}, action=deepcopy(action))
        dialog = dict(kind="dialog", target="Confirm", window={}, action=action,
                      answer=dict(requested=True), round_trip=trip)
        report, publish = self.linked_steps('{input="Field",text=""},{dialog="Confirm",button="OK"}',
                                            [field, dialog])
        for label, origin in (("first", field), ("last", dialog)):
            with self.subTest(record=label):
                with patch.dict(origin["action"], text=SECRET):
                    publish()
                self.status(code="invalid_report")
        (self.root / "module.1s").write_bytes(b"// changed")
        publish()
        self.assertEqual(self.status()["freshness"], "stale")
        # Rewriting the saved request as well cannot bypass the bound TOML.
        report["inputs"]["parameters"]["steps"][0]["text"] = "x"
        action["text"] = field["action"]["text"] = "x"
        publish()
        self.status(code="invalid_report")

    def test_resume_action_intent_listbox_and_table_keys(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        state = dict(items=["x"], index=0, text="x")
        select = dict(returned=True, listbox=True, selected_index=0, text="x", selection_verified=True,
                      before=state, after=state, unchanged=True, notification_sent=False)
        records = [dict(kind="select", target="List", element_class="LISTBOX", action=select, round_trip=trip)]
        for index, (name, vk) in enumerate((("Insert", 45), ("Delete", 46), ("F9", 120), ("PageUp", 33))):
            kind = ("add_row", "delete_row", "key", "key")[index]
            record = dict(kind=kind, target=kind if index < 2 else name, action=dict(returned=True, key=name, vk=vk),
                          round_trip=trip)
            if index < 2:
                record.update(before=dict(rows=index), round_trip=dict(trip, rows=1-index, row=1))
            records.append(record)
        save = self.form_scenario('{select="List",text="x"},{add_row=true},{delete_row=true},'
                                  '{key="F9"},{key="pageup"}', records)
        for record in records:
            with self.subTest(step=record["target"]):
                change = dict(text=SECRET) if record["kind"] == "select" else dict(key="Enter", vk=13)
                with patch.dict(record["action"], change):
                    save()
                self.status(code="invalid_report")

    def test_resume_table_action_checks_initial_state_even_with_dialog(self):
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[])
        before = dict(trip, number=1, row=2, rows=3, column="qty")
        final = dict(trip, row=2, rows=3, column="Qty")
        cell = dict(kind="cell", target="Quantity", column="Qty", action=dict(returned=True, committed=True),
                    before=before, calls=[before], modal={})
        dialog = dict(kind="dialog", target="Confirm", window={}, action=cell["action"], answer=dict(requested=True),
                      calls=[dict(final, number=2)], round_trip=dict(final, calls=2))
        save = self.form_scenario('{cell="Quantity",row=2,text="3"},{dialog="Confirm",button="OK"}', [cell, dialog])
        for change in (dict(row=1), dict(row=True), dict(table_error=SECRET), dict(state_error=SECRET),
                       dict(column="Other")):
            with self.subTest(field=next(iter(change))):
                cell["before"] = cell["calls"][0] = before | change
                save()
                self.status(code="invalid_report")
        cell["calls"][0] = before
        cell["before"] = dict(before, row=1)
        save()
        self.status(code="invalid_report")

    def test_resume_cell_cannot_hide_a_first_call_failure(self):
        trip = dict(returned=True, complete=True, messages=[], diagnostics=[], row=1, rows=2, column="Qty")
        first = dict(trip, number=1)
        cell = dict(kind="cell", target="Qty", action=dict(returned=True, committed=True),
                    calls=[first, dict(trip, number=1001)], round_trip=dict(trip, calls=2))
        save = self.form_scenario('{cell="Qty",row=1,text="3"}', [cell])
        for change in (dict(row=2), dict(row=True), dict(table_error=SECRET), dict(state_error=SECRET)):
            with self.subTest(change=change):
                cell["calls"][0] = first | change
                save()
                self.status(code="invalid_report")

    def test_controller_proof_modal_chain_merges_all_calls_in_order(self):
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[])
        records = [dict(kind="click", target="Start", modal={}, action=dict(returned=False),
                        calls=[dict(trip, messages=["first"], number=1)]),
                   dict(kind="dialog", target="First", window={}, answer=dict(requested=True), modal={}, calls=[]),
                   dict(kind="dialog", target="Last", window={}, answer=dict(requested=True), action=dict(returned=True),
                        calls=[dict(trip, messages=["last"], number=3, rows=2)],
                        round_trip=dict(trip, calls=2, messages=["first", "last"], rows=2)),
                   dict(kind="message", target="first", round_trip=trip)]
        save = self.form_scenario('{click="Start"},{dialog="First",button="Yes"},'
                                  '{dialog="Last",button="OK"},{message="first"}', records)
        for index, change in ((0, dict(complete=False)), (0, dict(messages=["last"])),
                              (2, dict(rows=3)), (2, dict(messages=[]))):
            with self.subTest(index=index, change=change):
                original, = records[index]["calls"]
                records[index]["calls"] = [original | change]
                save()
                records[index]["calls"] = [original]
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_controller_proof_legacy_reports_still_check_form_observations(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "passed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nsteps=[{value="Name",text="42"}]\n')
        form = dict(found=True)
        trip = dict(returned=True, complete=True, diagnostics=[], messages=[], value="42")
        step = dict(kind="value", target="Name", index=1, issue=None, status="passed", round_trip=trip)
        ops = [dict(name="check", status="passed", value="1", diagnostics=[]),
               dict(name="open", status="passed", value="1", diagnostics=[], form=form, form_issues=[]),
               dict(name="result", status="passed", value=None, diagnostics=[], steps=[step], form_issues=[])]
        report, _, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        legacy_report(report)
        for comparison in (True, False):
            if not comparison:
                del report["comparison"]
            save()
            self.assertEqual(self.status()["result"], "passed")
            for obj, key, value in ((form, "found", False), (trip, "value", "99"), (ops[-1], "steps", [])):
                with self.subTest(comparison=comparison, key=key):
                    original = obj[key]
                    obj[key] = value
                    save()
                    obj[key] = original
                    self.status(code="invalid_report")

    def action_records(self, parameters, actions, *, linked=False):
        write_project(self.root, project_id=SECRET, tests=(("result", "passed"),))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\n' + parameters + '\n')
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open")]
        result = dict(name="result", status="passed", value="clicked:1", diagnostics=[], form_issues=[],
                      actions=actions, click=deepcopy(actions[-1]))
        ops.append(result)
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        if linked:
            report["comparison"]["stand_sha256"] = sha256_bytes(b"synthetic-stand")

            def publish():
                self.link_window(report, protocol, save, dict(found=True, actions=actions, click=result["click"]))

            publish()
            return report, result, publish
        self.assertEqual(self.status()["result"], "passed")
        return report, result, save

    def test_controller_proof_click_id_and_older_click(self):
        click = dict(record_id=42, action="click", found=True, returned=True, button=dict(inside_client=True))
        report, result, save = self.action_records("click_id=42", [click])
        for change in (dict(found=False), dict(returned=False), dict(button=dict(inside_client=False)),
                       dict(record_id=43), dict(action="type"), dict(requested=False)):
            with self.subTest(change=change):
                result.update(actions=[click | change], click=click | change)
                save()
                self.status(code="invalid_report")
        result.update(actions=[click], click=dict(click, returned=False))
        save()
        self.status(code="invalid_report")
        legacy_report(report)
        del result["actions"]
        result["click"] = dict(click)
        del result["click"]["action"]
        save()
        self.assertEqual(self.status()["tests"], "passed")
        result["click"]["found"] = False
        save()
        self.status(code="invalid_report")

    def test_controller_proof_type_and_click_in_order(self):
        field = dict(record_id=20, action="type", found=True, returned=True, field=dict(inside_client=True))
        click = dict(record_id=42, action="click", found=True, returned=True, button=dict(inside_client=True))
        report, result, save = self.action_records('actions="type:20=test,click:42"', [field, click])
        for actions in ([click], [click, field], [dict(field, field=dict(inside_client=False)), click],
                        [dict(field, returned=False), click], [field, click, click]):
            with self.subTest(actions=actions):
                result["actions"] = actions
                save()
                self.status(code="invalid_report")
        result.update(actions=[field, click], value="clicked:0")
        report["stages"][-1]["tests"][0]["value"] = result["value"]
        save()
        self.status(code="invalid_report")

    def test_resume_audit_legacy_type_text_and_count(self):
        field = dict(record_id=20, action="type", found=True, returned=True, field=dict(inside_client=True),
                     text="а=б", characters_sent=3, text_after="formatted")
        click = dict(record_id=42, action="click", found=True, returned=True, button=dict(inside_client=True))
        report, _, publish = self.action_records('actions="type:20=а=б,click:42"', [field, click], linked=True)
        for legacy in (False, True):
            if legacy:
                legacy_report(report)
                del report["comparison"]
            publish()
            self.assertEqual(self.status()["tests"], "passed")
            for change in (dict(text="а=в"), dict(characters_sent=0), dict(characters_sent=3.0),
                           dict(text=None), dict(identity_rechecked=False)):
                with self.subTest(legacy=legacy, change=change), patch.dict(field, change):
                    publish()
                    self.status(code="invalid_report")
        del field["text"], field["characters_sent"]
        publish()
        self.assertEqual(self.status()["tests"], "passed")

    def test_launcher_forms_fixture_commands_follow_result(self):
        write_project(self.root, project_id=SECRET, tests=(("result", "failed"), ("verify", "passed"),
                                                           ("post", "passed")))
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nfixture_post=true\nfixture_mode="existing"\n'
                         'form_object="Документ.Выписка"\nfixture_setup="synthetic"\nfixture_verify="synthetic"\n')
        ops = [dict(name=name, status="passed", diagnostics=[], value="1")
               for name in ("check", "open", "result", "post", "verify")]
        ops[2].update(status="failed", form_issues=["the form was not closed"])
        ops[3].update(value="1|1", posting=dict(returned=1, posted=1, errors=[]))
        report, protocol, save = self.native_records(base_scenario(operations=ops),
                                                    configuration=True, runtime="forms")
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["cleanup"]["status"]), ("passed", "passed", "unknown"))
        protocol["operations"][-2:] = reversed(protocol["operations"][-2:])
        save()
        self.status(code="invalid_report")

    def fixture_records(self, *, steps=False, expected_failure=False):
        mode = ('fixture_operations=[{id="a",action="post"},{id="b",action="unpost"}]'
                if steps else "fixture_post=true")
        commands = ["post-a", "verify-a", "unpost-b", "verify-b"] if steps else ["post"]
        commands.append("verify")
        expected = "failed" if expected_failure else "passed"
        write_project(self.root, project_id=SECRET, tests=[(name, expected) for name in commands])
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[platform.parameters]\nfixture_mode="existing"\nform_object="Документ.Выписка"\n'
                         'fixture_setup="synthetic"\nfixture_verify="synthetic"\n' + mode + "\n")
        ops = [dict(name=name, status="passed", diagnostics=[], value="1") for name in ("check", "open", "result")]
        for command in commands:
            op = dict(name=command, status=expected, diagnostics=[])
            if command.startswith("verify"):
                op.update(value=None if expected_failure else SECRET,
                          diagnostics=[{"message": SECRET}] if expected_failure else [])
            else:
                returned = 0 if expected_failure else 1
                posted = 0 if expected_failure or command.startswith("unpost") else 1
                op.update(value=f"{returned}|{posted}",
                          posting=dict(returned=returned, posted=posted, errors=[SECRET] if expected_failure else []))
            ops.append(op)
        report, protocol, save = self.native_records(base_scenario(operations=ops), configuration=True, runtime="forms")
        self.assertEqual(self.status()["tests"], "passed")
        return report["stages"][-1]["tests"], protocol["operations"][3:], save

    def check_fixture_evidence(self, *, steps):
        tests, ops, save = self.fixture_records(steps=steps)
        for row, op in zip(tests, ops, strict=True):
            with self.subTest(command=op["name"], change="row diagnostics"):
                row["diagnostics"] = [{"message": SECRET}]
                save()
                row["diagnostics"] = []
                self.status(code="invalid_report")
            changes = [dict(diagnostics=[{"message": SECRET}])]
            if op["name"].startswith("verify"):
                changes.extend([dict(value=None), dict(value=1)])
            else:
                with self.subTest(command=op["name"], change="missing posting"):
                    posting = op.pop("posting")
                    save()
                    op["posting"] = posting
                    self.status(code="invalid_report")
                changes.extend([dict(value="0|0", posting=dict(returned=0, posted=0, errors=[SECRET])),
                                dict(posting=dict(posting, errors=[SECRET])),
                                dict(posting=dict(posting, returned=True)),
                                dict(posting=dict(posting, posted=1 - posting["posted"])),
                                dict(value="1|0" if posting["posted"] else "1|1")])
            for change in changes:
                with self.subTest(command=op["name"], fields=list(change)):
                    old_op, old_row = dict(op), dict(row)
                    op.update(change)
                    row.update(value=op["value"], diagnostics=op["diagnostics"])
                    save()
                    op.update(old_op)
                    row.update(old_row)
                    self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_fixture_post_and_verify_evidence(self):
        self.check_fixture_evidence(steps=False)

    def test_fixture_named_post_unpost_and_verify_evidence(self):
        self.check_fixture_evidence(steps=True)

    def test_fixture_expected_post_and_verify_failure(self):
        self.fixture_records(expected_failure=True)
        self.assertEqual(self.independent()["result"], "passed")

    def blocked_records(self, *, configuration=False, runtime=None):
        report, protocol, save = self.native_records(configuration=configuration, runtime=runtime)
        platform, tests = report["stages"][-2:]
        report["status"] = platform["status"] = protocol["status"] = "blocked"
        report["exit_code"] = 2
        report["platform_checked"] = platform["platform_checked"] = protocol["platform_checked"] = False
        tests.pop("tests")
        tests["status"] = "skipped"
        protocol["operations"] = []
        return report, platform, protocol, save

    def test_native_stop_evidence_excludes_success(self):
        report, protocol, save = self.native_records()
        platform = report["stages"][-2]
        trace = {"schema_version": 1, "run_id": ID, "events": [], "status": "ready"}
        platform["open"] = protocol["open"] = {"startup": trace}
        protocol["native_timeout_phase"] = None
        save()
        self.assertEqual(self.status()["result"], "passed")
        protocol["reason"] = None
        for record, key, value in ((protocol, "native_timeout_phase", "ert-operation"),
                                   (protocol, "native_timeout_phase", "ownership"),
                                   (protocol, "reason", "cancelled"), (protocol, "reason", "calculation_timeout"),
                                   (trace, "status", "cancelled"), (trace, "status", "blocked")):
            with self.subTest(value=value):
                original = record[key]
                record[key] = value
                save()
                record[key] = original
                data = self.status(code="invalid_report")
                self.assertIsNone(data["platform_checked"])
                self.assertIsNone(data["cancelled"])
                self.assertIsNone(data["timed_out"])
                self.assertEqual(self.independent(code="invalid_report"), data)

    def test_native_stop_evidence_preserves_consistent_blocked(self):
        report, platform, protocol, save = self.blocked_records()
        trace = {"schema_version": 1, "run_id": ID, "events": [], "status": "cancelled"}
        platform["open"] = protocol["open"] = {"startup": trace}
        for row in (report, platform, protocol):
            row.update(cancelled=True, reason="cancelled")
        save()
        data = self.status()
        self.assertEqual((data["result"], data["cancelled"], data["timed_out"]), ("blocked", True, False))
        trace["status"] = "blocked"
        for native, phase in (("open-base", "open"), ("ert-operation", "calculation"),
                              ("modal-recovery", "calculation"), ("session", "total"), ("shutdown", "shutdown")):
            with self.subTest(phase=native):
                for row in (report, platform, protocol):
                    row.update(cancelled=False, timeout_phase=phase, reason=phase + "_timeout")
                protocol["native_timeout_phase"] = native
                save()
                data = self.status()
                self.assertEqual((data["result"], data["timeout_phase"], data["timed_out"], data["cancelled"]),
                                 ("blocked", phase, True, False))
                protocol["native_timeout_phase"] = "session" if phase != "total" else "ownership"
                save()
                self.status(code="invalid_report")

    def test_operation_value_is_checked_with_its_json_type(self):
        write_project(self.root, project_id=SECRET,
                      tests=[{"name": "control-42", "expect": "passed", "expect_value": "1"}])
        scenario = base_scenario(operations=[{"name": "control-42", "status": "passed", "value": 1}])
        report, protocol, save = self.native_records(scenario)
        self.assertEqual(self.status()["tests"], "passed")
        project = config77.load_project(self.project)
        for value in (True, 1.0):
            with self.subTest(value=value):
                protocol["operations"][0]["value"] = value
                self.assertEqual(run77._judge_tests(project, protocol, True).status, "failed")
                save()
                self.status(code="invalid_report")
        report.update(status="failed", exit_code=1)
        report["stages"][-1] = run77._judge_tests(project, protocol, True).as_dict()
        save()
        self.assertEqual(self.status()["tests"], "failed")
        protocol["operations"][0]["value"] = [{"answer": 1}]
        report["stages"][-1]["tests"][0]["value"] = [{"answer": True}]
        save()
        self.status(code="invalid_report")

    def check_value_spelling(self, actual, replacement):
        write_project(self.root, project_id=SECRET,
                      tests=[dict(name="control-42", expect="passed", expect_value=str(replacement))])
        operation = dict(name="control-42", status="passed", value=actual)
        report, protocol, save = self.native_records(base_scenario(operations=[operation]))
        self.assertEqual(run77._judge_tests(config77.load_project(self.project), protocol, True).status, "failed")
        self.assertEqual(self.status()["tests"], "failed")
        stage = report["stages"][-1]
        row, = stage["tests"]
        row.update(value=replacement, value_met=True, expectation_met=True)
        stage.update(status="passed", reason=None)
        report.update(status="passed", exit_code=0, reason=None)
        save()
        self.status(code="invalid_report")

    def test_expect_value_uses_operation_sign_of_zero(self):
        self.check_value_spelling(-0.0, 0.0)

    def test_expect_value_uses_operation_key_order(self):
        self.check_value_spelling({"a": 1, "b": 2}, {"b": 2, "a": 1})

    def test_native_shutdown_verdict_must_agree_with_checked_and_cleanup(self):
        report, protocol, save = self.native_records()
        shutdown = report["shutdown"]
        for verdict in ("ok", "passed"):
            shutdown["status"] = verdict
            save()
            data = self.status()
            self.assertEqual((data["result"], data["cleanup"]["status"]), ("passed", "verified"))
        for verdict in ("blocked", "failed"):
            with self.subTest(verdict=verdict):
                shutdown["status"] = verdict
                save()
                self.status(code="invalid_report")
        platform, tests = report["stages"][-2:]
        report["status"] = platform["status"] = protocol["status"] = "blocked"
        report["exit_code"] = 2
        report["platform_checked"] = platform["platform_checked"] = protocol["platform_checked"] = False
        tests.pop("tests")
        tests["status"] = "skipped"
        save()
        data = self.status()
        self.assertEqual((data["result"], data["cleanup"]["status"]), ("blocked", "failed"))

    def test_launcher_checked_session_requires_preserved_processes(self):
        report, platform, protocol, save = self.launcher_records()
        shutdown = protocol["shutdown"]
        shutdown.update(status="passed", issues=[])
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        for preserved in (None, False):
            with self.subTest(others_preserved=preserved):
                if preserved is None:
                    del shutdown["others_preserved"]
                else:
                    shutdown["others_preserved"] = preserved
                save()
                data = self.status(code="invalid_report")
                self.assertIsNone(data["platform_checked"])
                self.assertIsNone(data["tests"])
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_native_positive_shutdown_requires_consistent_launcher_evidence(self):
        report, protocol, save = self.native_records()
        shutdown = report["shutdown"]
        shutdown.update(status="passed", issues=[])
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        for key, value in (("server_exit_code", 1), ("server_exit_code", False), ("server_exit_code", None),
                           ("issues", [SECRET]), ("issues", {}), ("forced_cleanup", True)):
            with self.subTest(key=key, value=value):
                previous = shutdown[key]
                shutdown[key] = value
                save()
                self.status(code="invalid_report")
                shutdown[key] = previous

    def test_unchecked_owned_session_with_no_shutdown_verdict_keeps_negative_evidence(self):
        report, platform, protocol, save = self.blocked_records()
        trace = {"schema_version": 1, "run_id": ID, "events": [
            {"stage": "server_owned", "ownership_verified": True, "pid": 123}]}
        platform["open"] = protocol["open"] = {"startup": trace}
        shutdown = report["shutdown"]
        del shutdown["status"]
        for code, issues in ((7, []), (0, [SECRET]), (7, [SECRET]), (False, []), (0, {})):
            with self.subTest(code=code, issues=issues):
                shutdown.update(server_exit_code=code, issues=issues)
                save()
                data = self.status()
                self.assertEqual((data["result"], data["tests"]), ("blocked", "skipped"))
                self.assertIs(data["one_c_started"], True)
                self.assertIs(data["platform_checked"], False)
                self.assertIs(data["cleanup"]["cleanup_verified"], True)
                self.assertIs(data["cleanup"]["others_preserved"], True)
                self.assertEqual(data["cleanup"]["status"], "failed")

    def test_direct_base_must_match_saved_stand_without_probing_it(self):
        report, protocol, save = self.native_records()
        report["comparison"]["stand_sha256"] = "a" * 64
        declared = report["comparison"]["stand"]["base"]
        with patch.object(project_status77, "_open_fd", wraps=project_status77._open_fd) as opened:
            for base in (declared["name"], declared):
                report["platform"]["base"] = base
                save()
                self.assertEqual(self.status()["freshness"], "inputs_match")
            for base in ("other", dict(declared, sha256="b" * 64), None):
                with self.subTest(base=base):
                    report["platform"]["base"] = base
                    save()
                    self.status(code="invalid_report")
            self.assertNotIn("excluded-base", [call.args[1] for call in opened.call_args_list])
        report["platform"]["base"] = declared["name"]
        save()
        self.stand.write_text(self.stand.read_text(encoding="utf-8").replace("excluded-base", "changed"),
                              encoding="utf-8")
        self.assertEqual(self.status()["freshness"], "stale")

    def test_unchecked_native_protocol_cannot_be_detached(self):
        report, platform, protocol, save = self.blocked_records()
        trace = {"schema_version": 1, "run_id": ID, "events": [
            {"stage": "server_owned", "ownership_verified": True, "pid": 123}]}
        platform["open"] = protocol["open"] = {"startup": trace}
        save()
        data = self.status()
        self.assertEqual((data["one_c_started"], data["cleanup"]["status"]), (True, "verified"))
        path = self.folder / "platform-result.json"
        path.write_bytes(b"{}")
        self.status(code="invalid_report")
        del report["platform_protocol"]
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        path.unlink()
        self.status(code="invalid_report")
        legacy_report(report)
        atomic_json(self.final, report)
        legacy = self.status()
        self.assertEqual((legacy["result"], legacy["cleanup"]["status"]), ("blocked", "unknown"))
        self.assertIsNone(legacy["one_c_started"])
        self.assertIsNone(legacy["cleanup"]["cleanup_verified"])

    def launcher_failure_without_protocol(self):
        report, platform, protocol, save = self.blocked_records()
        del report["platform_protocol"]
        (self.folder / "platform-result.json").unlink()
        report.update(shutdown=None, reason="native_launcher_error")
        platform.update(open=None, load=None, shutdown=None, reason=report["reason"])
        self.final.unlink()
        marker = self.folder / "run-progress.json"
        progress = json.loads(marker.read_bytes())
        progress.update(stage="platform_check", backend="native", input_version=report["input_version"])
        atomic_json(marker, progress)
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        return report, path

    def test_resume_cancelled_startup_survives_launcher_failure(self):
        report, path = self.launcher_failure_without_protocol()
        for owned in (True, False):
            with self.subTest(owned=owned):
                self.final.unlink(missing_ok=True)
                events = [dict(stage="server_owned", pid=123, ownership_verified=True)] if owned else []
                atomic_json(path, dict(schema_version=1, run_id=ID, events=events, status="cancelled", error=SECRET))
                pending = self.status()
                self.assertIs(pending["cancelled"], True)
                self.assertIs(pending["one_c_started"], True if owned else None)
                atomic_json(self.final, report)
                self.start()
                data = self.status()
                self.assertIs(data["cancelled"], True)
                self.assertIs(data["one_c_started"], pending["one_c_started"])
                self.assertEqual((data["result"], data["tests"], data["cleanup"]["status"]),
                                 ("blocked", "skipped", "unknown"))
                self.assertEqual(data, self.independent())

    def test_final_launcher_failure_preserves_owned_startup(self):
        report, path = self.launcher_failure_without_protocol()
        trace = {"schema_version": 1, "run_id": ID, "events": [
            {"stage": "server_owned", "ownership_verified": True, "pid": 123}]}
        atomic_json(path, trace)
        self.assertIs(self.status()["one_c_started"], True)
        atomic_json(self.final, report)
        self.start()
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["cleanup"]["status"]), ("blocked", "skipped", "unknown"))
        self.assertIs(data["one_c_started"], True)
        self.assertIs(data["platform_checked"], False)
        self.assertEqual(data, self.independent())
        atomic_json(path, dict(trace, run_id="other"))
        self.status(code="invalid_report")
        trace["events"][0]["ownership_verified"] = False
        atomic_json(path, trace)
        self.assertIsNone(self.status()["one_c_started"])
        path.unlink()
        self.assertIsNone(self.status()["one_c_started"])

    def test_native_expected_hash_and_actual_evidence_are_distinct(self):
        scenario = base_scenario(result_files=[{"name": "r.csv", "size_bytes": 3, "expected_sha256": "a" * 64}])
        report, protocol, save = self.native_records(scenario)
        item, = report["result_files"]
        self.assertIs(item["sha256_matches"], False)
        spec = {"path": item["path"], "sha256": "a" * 64, "complete": True}
        protocol.update(status="passed", result_files=[spec])
        save()
        self.assertEqual(self.status()["result"], "blocked")
        spec["sha256"] = item["sha256"]
        save()
        self.status(code="invalid_report")
        spec["sha256"] = "a" * 64
        save()
        (self.folder / item["path"]).write_bytes(b"yyy")
        self.status(code="invalid_report")

    def add_compile_error(self, platform, module):
        path = self.folder / "base-session-log.txt"
        base = self.root / "excluded-base"
        with (base / basecopy77.LOG).open("ab") as stream:
            stream.write(LOG_LINE.replace("{(3)", "{" + module + "(3)").encode("cp1251"))
        log = platform["base_copy"]["session_log"]
        log.update(basecopy77.session_log(base, log["offset"], path))
        log["file"] = file_evidence(path, root=self.folder, complete=True)
        return log["entries"]

    def test_changed_module_compilation_reclassifies_clean_blocked(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        entries = self.add_compile_error(platform, "Глобальный модуль")
        stage = Stage("platform_check", required=True).finish("blocked", shutdown=report["shutdown"])
        run77._configuration_compiled(stage, dict(protocol), {"rows": report["stages"][0]["changed"]}, entries)
        self.assertEqual(stage.status, "failed")
        platform.update(stage.details, reason=stage.reason, status=stage.status)
        report.update(status=stage.status, reason=stage.reason, exit_code=1)
        save()
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("failed", "skipped", 1))
        self.assertIs(data["platform_checked"], False)
        self.assertIsNone(data["one_c_started"])
        for key in ("forced_cleanup", "cleanup_verified"):
            with self.subTest(key=key):
                report["shutdown"][key] = not report["shutdown"][key]
                save()
                self.status(code="invalid_report")
                report["shutdown"][key] = not report["shutdown"][key]
        platform["configuration_diagnostics"][0]["changed"] = False
        save()
        self.status(code="invalid_report")
        platform["configuration_diagnostics"][0]["changed"] = True
        del report["platform_protocol"]
        legacy_report(report)
        atomic_json(self.final, report)
        self.assertEqual(self.status()["result"], "failed")

    def test_changed_module_diagnostics_cannot_coexist_with_passed(self):
        report, protocol, save = self.native_records(configuration=True)
        platform = report["stages"][-2]
        platform["configuration_diagnostics"] = [{"changed": False, "message": SECRET}]
        save()
        self.assertEqual(self.status()["result"], "passed")
        platform["configuration_diagnostics"][0]["changed"] = True
        save()
        self.status(code="invalid_report")
        # A successful launcher can still be reclassified by the executor.
        report["status"] = platform["status"] = "failed"
        report["exit_code"] = 1
        tests = report["stages"][-1]
        tests.pop("tests")
        tests["status"] = "skipped"
        save()
        self.assertEqual(self.status()["result"], "failed")
        platform["configuration_diagnostics"][0]["changed"] = False
        save()
        self.status(code="invalid_report")

    def test_session_log_cannot_hide_changed_module_compilation_error(self):
        self.configuration_profile()
        entry = {"event": "GrbgSyntaxErr", "text": "Х = ; : {Глобальный модуль(3)}: " + SECRET}
        with patch.object(basecopy77, "session_log", return_value={"count": 1, "entries": [entry]}):
            report = self.execute()
        self.assertEqual(report["status"], "failed")
        self.assertEqual(self.status()["result"], "failed")
        platform = report["stages"][-2]
        self.assertTrue(platform["configuration_diagnostics"][0]["changed"])
        report["stages"][-1] = self.execute(run_id="clean")["stages"][-1]
        report.update(status="passed", exit_code=0, reason=None)
        platform.update(status="passed", reason=None)
        for case in ("changed", "missing"):
            with self.subTest(case=case):
                if case == "changed":
                    platform["configuration_diagnostics"][0]["changed"] = False
                else:
                    del platform["configuration_diagnostics"]
                atomic_json(self.final, report)
                self.status(code="invalid_report")
        entry["text"] = "Х = ; : {Документ.Прочий.Модуль Документа(3)}: " + SECRET
        atomic_json(self.final, report)
        self.assertEqual(self.status()["result"], "passed")

    def with_session_events(self, lines):
        # Exercise the actual writer, including its cp1251 quoting and 200-entry limit.
        write_log = basecopy77.session_log

        def record(base, offset, evidence):
            with (base / basecopy77.LOG).open("ab") as stream:
                stream.write(lines.encode("cp1251"))
            return write_log(base, offset, evidence)

        self.configuration_profile()
        with patch.object(basecopy77, "session_log", record):
            return self.execute()

    def test_configuration_stream_cannot_change_owner_to_hide_error(self):
        report = self.with_session_events(LOG_LINE.replace("{(3)", "{Глобальный модуль(3)"))
        self.assertEqual(self.status()["result"], "failed")
        platform = report["stages"][-2]
        self.assertTrue(platform.pop("configuration_diagnostics")[0]["changed"])
        report["stages"][-1] = self.execute(run_id="clean")["stages"][-1]
        report.update(status="passed", reason=None, exit_code=0)
        platform.update(status="passed", reason=None)
        changed, = report["stages"][0]["changed"]
        changed["file"] = "other.1s"
        atomic_json(self.final, report)
        data = self.status(code="invalid_report")
        self.assertEqual(data, self.independent(code="invalid_report"))

    def test_rebuilt_md_cannot_hide_changes_from_session_log(self):
        report, protocol, save = self.native_records(configuration=True)
        configuration, static, _, platform, _ = report["stages"]
        self.assertNotEqual(configuration["md_sha256"], configuration["template_sha256"])
        events = self.add_compile_error(platform, "Глобальный модуль")
        stage = Stage("platform_check", required=True).finish("passed", shutdown=report["shutdown"])
        run77._configuration_compiled(stage, dict(protocol), {"rows": configuration["changed"]}, events)
        self.assertEqual(stage.status, "failed")
        # The MD/template comparison also works without the newer edit-list digest.
        legacy_report(report)
        configuration["unchanged_modules"] += len(configuration.pop("changed"))
        configuration.update(rebuilt=False, changed=[])
        static["configuration_modules"] = []
        for key in ("rebuilt", "changed", None):
            with self.subTest(omitted=key):
                if key:
                    old = configuration.pop(key)
                save()
                if key:
                    configuration[key] = old
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_rebuilt_md_requires_a_real_replacement(self):
        self.configuration_profile()
        (self.root / "modules" / "ГлобальныйМодуль.1s").unlink()
        report = self.execute()
        configuration = report["stages"][0]
        self.assertIs(configuration["rebuilt"], False)
        self.assertEqual(configuration["md_sha256"], configuration["template_sha256"])
        self.assertEqual(self.status()["result"], "passed")
        module = self.root / "modules" / "ГлобальныйМодуль.1s"
        module.write_text(GLOBAL, encoding="utf-8", newline="")
        self.assertEqual(self.status()["freshness"], "stale")
        report = self.execute(run_id="edit")
        configuration = report["stages"][0]
        self.assertIs(configuration["rebuilt"], True)
        legacy_report(report)
        changed, = configuration["changed"]
        changed["sha256_before"] = changed["sha256_after"]
        path = self.runs / "edit" / "run.json"
        atomic_json(path, report)
        self.status("edit", code="invalid_report")

    def test_rebuilt_md_partial_list_cannot_hide_global_error(self):
        self.configuration_profile()
        other = self.root / "modules" / "Документ" / "Выписка" / "МодульДокумента.1s"
        other.parent.mkdir(parents=True)
        other.write_text("// synthetic\n", encoding="utf-8")
        report = self.execute()
        configuration, static, _, platform, _ = report["stages"]
        self.assertEqual(len(configuration["changed"]), 2)
        self.assertEqual(self.status()["result"], "passed")
        entries = self.add_compile_error(platform, "Глобальный модуль")
        stage = Stage("platform_check", required=True).finish("passed", shutdown=report["shutdown"])
        run77._configuration_compiled(stage, {}, {"rows": configuration["changed"]}, entries)
        self.assertEqual(stage.status, "failed")
        row, = [r for r in configuration["changed"] if r["file"] == "ГлобальныйМодуль.1s"]
        configuration["changed"].remove(row)
        configuration["unchanged_modules"] += 1
        static["configuration_modules"].remove(row["path"])
        platform["configuration_diagnostics"] = run_status77.md77.configuration_diagnostics(
            platform["base_copy"]["session_log"]["entries"], configuration["changed"])
        self.assertIs(platform["configuration_diagnostics"][0]["changed"], False)
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        # The two copies share the same dict in the producer. Removing the
        # digest from both must not turn a new report into a legacy one.
        report["configuration"].pop("changes_sha256")
        self.assertNotIn("changes_sha256", configuration["evidence"][0])
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        del report["input_version"]
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_md_new_evidence_does_not_allow_a_downgrade(self):
        self.configuration_profile()
        report = self.execute()
        platform = report["stages"][-2]
        log = platform["base_copy"]["session_log"]
        fields = [(platform, key, platform[key]) for key in ("run_id", "ert_sha256", "simulation_phase_ends_s")]
        fields.append((log, "file", log["file"]))
        legacy_report(report)
        for row, key, value in fields:
            with self.subTest(field=key):
                row[key] = value
                atomic_json(self.final, report)
                del row[key]
                self.status(code="invalid_report")

    def test_legacy_configuration_without_edit_digest_remains_readable(self):
        self.configuration_profile()
        report = self.execute()
        legacy_report(report)
        del report["comparison"]
        atomic_json(self.final, report)
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "unknown"))

    def test_ert_stream_legacy_normalization_and_stale_source(self):
        write_project(self.root, project_id=SECRET, source_text="// проверка →\nСообщить(42);\n")
        self.project.write_text(self.project.read_text(encoding="utf-8").replace(
            "[build]", "[build]\nlegacy_normalize=true"), encoding="utf-8")
        report = self.execute()
        self.assertTrue(report["stages"][1]["normalizations"])
        self.assertEqual(self.status()["result"], "passed")
        (self.root / "module.1s").write_bytes(b"// stale")
        self.assertEqual(self.status()["freshness"], "stale")

    def test_ert_stream_matches_saved_module_digest(self):
        report, protocol, save = self.native_records()
        build, platform = report["stages"][1:3]
        artifact = report["artifact"]
        path = self.folder / artifact["path"]
        container, module, _ = artifacts._container(path.read_bytes())
        text = artifacts.decompress_module(container.read_stream(module))
        digest = sha256_bytes(text)
        self.assertEqual(build["module_sha256"], digest)
        self.assertEqual(self.status()["result"], "passed")
        other = text.replace(b"42", b"41")
        self.assertNotEqual(text, other)
        forged = sha256_bytes(other)
        for label, payload, claimed in (
                ("digest", artifacts.compress_module(text), forged),
                ("module", artifacts.compress_module(other), digest),
                ("both", artifacts.compress_module(other), forged),
                ("truncated", artifacts.compress_module(text)[:-1], digest),
                ("trailing", artifacts.compress_module(text) + b"bad", digest)):
            with self.subTest(label=label):
                rebuilt = container.rebuild({module.entry_id: payload})
                if label == "module":
                    with self.assertRaises(artifacts.ErtError):
                        artifacts._verify_build(container, module.entry_id, text, rebuilt)
                path.write_bytes(rebuilt)
                artifact.update(file_evidence(path, root=self.folder, complete=True))
                build["module_sha256"] = artifact["module_sha256"] = claimed
                build["ert_sha256"] = platform["ert_sha256"] = protocol["ert_sha256"] = artifact["sha256"]
                save()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_ert_stream_expansion_bound_and_legacy(self):
        write_project(self.root, project_id=SECRET, source_text="//" + "x" * 65534)
        report = self.execute()
        legacy_report(report)
        report.pop("comparison")
        atomic_json(self.final, report)
        with patch.object(run_status77, "MAX_RECORD_BYTES", 65536):
            self.assertEqual(self.status()["freshness"], "unknown")
        with patch.object(run_status77, "MAX_RECORD_BYTES", 65535):
            self.status(code="invalid_report")

    def test_ert_preserved_streams_are_bound_to_matching_template(self):
        report, protocol, save = self.native_records()
        build, platform = report["stages"][1:3]
        artifact = report["artifact"]
        path = self.folder / artifact["path"]
        template = self.root / "form.ert"
        original, original_module, _ = artifacts._container(template.read_bytes())
        container, module, _ = artifacts._container(path.read_bytes())
        text = artifacts.decompress_module(container.read_stream(module))
        artifacts._verify_build(original, original_module.entry_id, text, path.read_bytes())
        self.assertEqual(self.status()["result"], "passed")
        for entry in container.directory_entries:
            if entry.object_type != 2 or entry.entry_id == module.entry_id:
                continue
            with self.subTest(stream=entry.name):
                tampered = container.rebuild({entry.entry_id: container.read_stream(entry) + b"!"})
                with self.assertRaises(artifacts.ErtError):
                    artifacts._verify_build(original, original_module.entry_id, text, tampered)
                path.write_bytes(tampered)
                artifact.update(file_evidence(path, root=self.folder, complete=True))
                build["ert_sha256"] = platform["ert_sha256"] = protocol["ert_sha256"] = artifact["sha256"]
                save()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        (self.root / "module.1s").write_bytes(b"// stale")
        self.status(code="invalid_report")
        # Today's template is no longer evidence of yesterday's streams.
        template.write_bytes(b"new template")
        self.assertEqual(self.status()["freshness"], "stale")

    def test_generated_ert_dialog_matches_recorded_hash_and_template(self):
        from harness77 import form77
        from test_ert_dialog import DIALOG, MODULE
        write_project(self.root, project_id=SECRET, source_text=MODULE)
        description = form77.describe(DIALOG)
        description["form"]["caption"] = SECRET
        atomic_json(self.root / "form.json", description)
        text = self.project.read_text(encoding="utf-8").replace("[build]", '[build]\nform="form.json"')
        self.project.write_text(text, encoding="utf-8")
        report, protocol, save = self.native_records()
        build, platform = report["stages"][1:3]
        form = build["form"]
        artifact = report["artifact"]
        path = self.folder / artifact["path"]
        compound, module, _ = artifacts._container(path.read_bytes())
        dialog = form77.dialog_entry(compound)
        payload = compound.read_stream(dialog)
        self.assertNotEqual(form["dialog_sha256"], form["template_dialog_sha256"])
        with patch.object(form77, "rebuild", side_effect=AssertionError(SECRET)):
            self.assert_read_only()
        for key in ("dialog_sha256", "template_dialog_sha256"):
            with self.subTest(key=key):
                original = form[key]
                form[key] = "1" * 64
                save()
                form[key] = original
                self.status(code="invalid_report")
        for entry in compound.directory_entries:
            if entry.object_type != 2 or entry.entry_id == module.entry_id:
                continue
            with self.subTest(stream=entry.name):
                data = (form77.dialog_payload(DIALOG, payload) if entry == dialog
                        else compound.read_stream(entry) + b"!")
                path.write_bytes(compound.rebuild({entry.entry_id: data}))
                artifact.update(file_evidence(path, root=self.folder, complete=True))
                build["ert_sha256"] = platform["ert_sha256"] = protocol["ert_sha256"] = artifact["sha256"]
                save()
                self.status(code="invalid_report")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))

    def test_generated_ert_metadata_may_be_preserved_or_replaced(self):
        from test_form77_references import (BASE_TEXT, COPY_TEXT, DIALOG, EMPTY_TEXT, MODULE, TALL,
                                            described, field, make_ert_with_copy, make_md)
        base = self.root / "excluded-base"
        base.mkdir()
        (base / "1Cv7.MD").write_bytes(make_md(BASE_TEXT))
        write_project(self.root, project_id=SECRET, source_text=MODULE)
        description = described()
        description["form"] = dict(TALL)
        description["controls"].append(field("Справочник.Контрагенты"))
        atomic_json(self.root / "form.json", description)
        text = self.project.read_text(encoding="utf-8").replace("[build]", '[build]\nform="form.json"')
        self.project.write_text(text, encoding="utf-8")
        for action, text in (("kept", COPY_TEXT), ("replaced", EMPTY_TEXT)):
            with self.subTest(action=action):
                (self.root / "form.ert").write_bytes(make_ert_with_copy(DIALOG, text, MODULE))
                report = self.execute(run_id=action)
                metadata = report["stages"][1]["form"]["ert_metadata"]
                self.assertEqual(metadata["action"], action)
                self.assertEqual(self.status(action)["result"], "passed")
                metadata["sha256" if action == "replaced" else "template_sha256"] = "0" * 64
                atomic_json(self.runs / action / "run.json", report)
                self.status(action, code="invalid_report")

    def test_configuration_stream_metadata_is_bound_to_saved_md(self):
        self.configuration_profile()
        module = self.root / "modules" / "Документ" / "Выписка" / "МодульДокумента.1s"
        module.parent.mkdir(parents=True)
        module.write_text("// synthetic\n", encoding="utf-8")
        report = self.execute()
        self.assertEqual(self.status()["result"], "passed")
        changed = report["stages"][0]["changed"]
        self.assertEqual(len(changed), 2)
        for row in changed:
            for key in ("file", "object", "module", "sha256_after"):
                with self.subTest(path=row["path"], key=key):
                    saved = row[key]
                    row[key] = "a" * 64 if key == "sha256_after" else SECRET
                    atomic_json(self.final, report)
                    row[key] = saved
                    self.status(code="invalid_report")
        # Even a consistent name/object pair can refer to a different stream.
        changed[0]["path"], changed[1]["path"] = changed[1]["path"], changed[0]["path"]
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_session_events_must_agree_with_archived_log(self):
        report = self.with_session_events(LOG_LINE.replace("{(3)", "{Глобальный модуль(3)"))
        platform = report["stages"][-2]
        log = platform["base_copy"]["session_log"]
        self.assertEqual(log["count"], 1)
        report["stages"][-1] = self.execute(run_id="clean")["stages"][-1]
        report.update(status="passed", reason=None, exit_code=0)
        platform.update(status="passed", reason=None)
        del platform["configuration_diagnostics"]
        entry, = log["entries"]
        for count, entries in ((1, []), (0, []), (1, [dict(entry, event="Other")]),
                               (1, [dict(entry, text=SECRET)])):
            with self.subTest(count=count, entries=len(entries)):
                log.update(count=count, entries=entries)
                atomic_json(self.final, report)
                data = self.status(code="invalid_report")
                self.assertEqual(data["cleanup"]["status"], "unknown")
                self.assertEqual(self.independent(code="invalid_report"), data)

    def test_session_events_validate_prefix_length_and_file_evidence(self):
        line = LOG_LINE.replace("{(3)", "{Документ.Прочий.Модуль Документа(3)").replace("Х =", '""Х"" =')
        report = self.with_session_events(line * 201)
        log = report["stages"][-2]["base_copy"]["session_log"]
        self.assertEqual((log["count"], len(log["entries"])), (201, 200))
        self.assertEqual(self.status()["result"], "passed")
        file = log.pop("file")
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        old = deepcopy(report)
        legacy_report(old)
        atomic_json(self.final, old)
        self.assertEqual(self.status()["result"], "passed")
        log["file"] = file
        for key, value in (("entries", log["entries"][:-1]), ("entries", log["entries"] + log["entries"][:1]),
                           ("count", True), ("count", 200), ("bytes", log["bytes"] + 1),
                           ("evidence", "../other.txt"), ("file", dict(file, sha256="0" * 64)),
                           ("file", dict(file, complete=False)), ("file", dict(file, run_id="other"))):
            with self.subTest(key=key):
                original = log[key]
                log[key] = value
                atomic_json(self.final, report)
                log[key] = original
                self.status(code="invalid_report")
        atomic_json(self.final, report)
        path = self.folder / log["evidence"]
        raw = path.read_bytes()
        path.write_bytes(raw[:-2] + b"  ")
        self.status(code="invalid_report")
        path.unlink()
        self.status(code="invalid_report")

    def test_session_events_after_inline_prefix_cannot_certify_success(self):
        ordinary = "20261022;10:00:00;ВВВ;E;Sys;OpenSession;0;;;\r\n"
        report = self.with_session_events(ordinary * 200 + LOG_LINE.replace("{(3)", "{Глобальный модуль(3)"))
        self.assertEqual(report["status"], "passed")
        self.assertEqual(self.status(code="invalid_report")["cleanup"]["status"], "unknown")

    def test_session_events_empty_log_and_detached_reference(self):
        self.configuration_profile()
        report = self.execute()
        copy = report["stages"][-2]["base_copy"]
        log = copy.pop("session_log")
        self.assertEqual((log["bytes"], log["count"], log["file"]["sha256"]), (0, 0, sha256_bytes(b"")))
        self.assertEqual(self.status()["result"], "passed")
        atomic_json(self.final, report)
        self.status(code="invalid_report")
        (self.folder / log["evidence"]).unlink()
        self.status(code="invalid_report")
        copy["session_log"] = {"path": basecopy77.LOG, "error": SECRET}
        atomic_json(self.final, report)
        self.assertEqual(self.status()["result"], "passed")

    def test_changed_dialog_owns_its_unchanged_module_in_the_session_log(self):
        from harness77 import form77
        from test_md77_forms import DIALOG, PROCESSING_FORM, added, forms_md

        self.configuration_profile()
        (self.root / "excluded-base" / "1Cv7.MD").write_bytes(forms_md())
        form = self.root / "modules" / PROCESSING_FORM
        form.parent.mkdir(parents=True)
        description = form77.describe(DIALOG)
        description["controls"].append(added(**{"class": "STATIC", "caption": SECRET}))
        atomic_json(form, description)
        report = self.execute()
        configuration = report["stages"][0]
        changed_form, = configuration["changed_forms"]
        self.assertNotIn(changed_form["module_path"], [row["path"] for row in configuration["changed"]])
        self.assertIn(changed_form["module_path"], report["stages"][1]["configuration_modules"])
        self.assertEqual(self.status()["result"], "passed")
        for key in ("file", "path", "module_file", "object", "module", "dialog_sha256_after"):
            with self.subTest(key=key):
                saved = changed_form[key]
                changed_form[key] = "a" * 64 if key == "dialog_sha256_after" else SECRET
                atomic_json(self.final, report)
                changed_form[key] = saved
                self.status(code="invalid_report")
        platform = report["stages"][-2]
        self.add_compile_error(platform, "Обработка.ВводАдреса.Форма.Модуль")
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_static_inputs_and_configuration_must_match(self):
        report = self.execute()
        static = report["stages"][0]
        source, = static["checked_modules"]
        for modules in ([], [dict(source, path=config77.path_tag(self.root / "other.1s"))],
                        [dict(source, role="global_context")]):
            with self.subTest(modules=modules):
                static["checked_modules"] = modules
                atomic_json(self.final, report)
                self.status(code="invalid_report")
        legacy_report(report)
        del static["checked_modules"], report["comparison"]
        atomic_json(self.final, report)
        self.assertEqual(self.status()["freshness"], "unknown")
        self.configuration_profile()
        report = self.execute(run_id="config")
        self.assertEqual(self.status("config")["result"], "passed")
        static = report["stages"][1]
        for record, key, bad in ((static["metadata"], "sha256", "0" * 64),
                                 (static["metadata"], "source", "stand"),
                                 (static["metadata"], "configuration", SECRET),
                                 (static, "configuration_modules", []),
                                 (static, "checked_modules", [source])):
            with self.subTest(key=key):
                original = record[key]
                record[key] = bad
                atomic_json(self.runs / "config" / "run.json", report)
                self.status("config", code="invalid_report")
                record[key] = original

    def test_static_dialog_required_for_every_input(self):
        self.configuration_profile()
        report = self.execute()
        static = report["stages"][1]
        self.assertEqual(static["skipped_checks"], [])
        inputs = [row for row in static["checked_modules"] if row["role"] == "input"]
        self.assertGreaterEqual(len(inputs), 2)
        for row in inputs:
            rules = row["context_rules"]
            self.assertIn("L7711", rules)
            for dialog, context in ((False, []), (False, rules), (True, []), (1, rules)):
                with self.subTest(module=row["module"], dialog=dialog, context=context):
                    row.update(dialog=dialog, context_rules=context)
                    atomic_json(self.final, report)
                    self.status(code="invalid_report")
            row.update(dialog=True, context_rules=rules)
        atomic_json(self.final, report)
        self.assertEqual(self.status()["result"], "passed")

    def test_native_copy_wait_deadline_and_busy_exclude_cleanup(self):
        report, protocol, save = self.native_records(configuration=True)
        report["comparison"]["wait_for_copy"] = True
        platform = report["stages"][-2]
        copy = platform["base_copy"]
        limit = report["deadlines"]["open_timeout_s"]
        target = history_inputs77.copy_path_tag(self.root / "excluded-copy")
        wait = copy["wait"] = dict(acquired=True, target=target, elapsed_s=limit,
                                   contended=True, contention_elapsed_s=limit - 1)
        save()
        # A successful acquisition immediately before expiry may round to the limit.
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        for key, value in (("elapsed_s", limit + 1), ("elapsed_s", limit + 0.001),
                           ("elapsed_s", True), ("elapsed_s", -1), ("contention_elapsed_s", limit + 1),
                           ("contended", False)):
            with self.subTest(key=key, value=value):
                original = wait[key]
                wait[key] = value
                save()
                wait[key] = original
                self.assertEqual(self.status(code="invalid_report")["cleanup"]["status"], "unknown")
        del copy["wait"]
        report["comparison"]["wait_for_copy"] = False
        platform["copy_busy"] = target
        save()
        data = self.status(code="invalid_report")
        self.assertIsNone(data["cleanup"]["lock_released"])
        self.assertEqual(data, self.independent(code="invalid_report"))

    def test_copy_busy_refusal_is_readable(self):
        self.configuration_profile()
        with patch.object(basecopy77, "acquire", side_effect=basecopy77.CopyPathBusy):
            report = self.execute()
        self.assertIn("copy_busy", report["stages"][-2])
        data = self.status()
        self.assertEqual((data["result"], data["tests"]), ("blocked", "skipped"))
        self.assertIsNone(data["cleanup"]["lock_released"])
        self.assertEqual(data["cleanup"]["status"], "not_applicable")
        report["stages"][-2]["copy_busy"] = history_inputs77.copy_path_tag(self.root / "other")
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_static_source_with_parent_component_and_later_profile_change(self):
        (self.root / "sub").mkdir()
        profile = self.project.read_text(encoding="utf-8")
        self.project.write_text(profile.replace('source = "module.1s"', 'source = "sub/../module.1s"'),
                                encoding="utf-8")
        report = self.execute()
        self.assertEqual(self.status()["freshness"], "inputs_match")
        static = report["stages"][0]
        binding = static.pop("source_paths_sha256")
        atomic_json(self.final, report)
        self.assertEqual(self.status()["freshness"], "inputs_match")
        static["source_paths_sha256"] = binding
        atomic_json(self.final, report)
        self.project.write_text(profile, encoding="utf-8")
        data = self.status()
        self.assertEqual((data["result"], data["freshness"]), ("passed", "stale"))
        self.assertEqual(self.independent(), data)
        static["checked_modules"][0]["path"] = config77.path_tag(self.root / "other.1s")
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_copy_wait_and_lock_must_identify_the_installed_copy(self):
        self.configuration_profile()
        project = config77.load_project(self.project)
        stand = config77.load_stand(self.stand)
        deadlines = config77.resolve_deadlines(project, stand, {})
        cancel = threading.Event()
        cancel.set()
        stopped = run77.execute(project, stand, deadlines, output_root=self.runs, run_id="queue",
                                wait_for_copy=True, cancel=cancel)
        self.assertFalse(stopped["stages"][-2]["base_copy"]["wait"]["acquired"])
        data = self.status("queue")
        self.assertEqual((data["result"], data["cancelled"], data["cleanup"]["status"]),
                         ("blocked", True, "not_applicable"))
        # One busy response, then the executor takes and releases its real synthetic lock.
        acquire = basecopy77.acquire
        busy = True

        def acquire_after_wait(*args):
            nonlocal busy
            if busy:
                busy = False
                raise basecopy77.CopyPathBusy
            return acquire(*args)

        cancel.clear()
        clock = ManualClock()
        with (patch.object(basecopy77, "acquire", acquire_after_wait), patch.object(run77, "Clock", return_value=clock),
              patch.object(cancel, "wait", clock.advance)):
            report = run77.execute(project, stand, deadlines, output_root=self.runs, run_id=ID,
                                   wait_for_copy=True, cancel=cancel)
        copy = report["stages"][-2]["base_copy"]
        wait = copy["wait"]
        self.assertTrue(wait["acquired"])
        self.start()
        data = self.status()
        self.assertEqual((data["result"], data["freshness"], data["cleanup"]["status"]),
                         ("passed", "inputs_match", "verified"))
        self.assertEqual(self.independent(), data)
        other = history_inputs77.copy_path_tag(self.root / "other" / stand.copy_path.name)
        for record, key, value in ((copy["lock"], "lock", "other.lock"), (wait, "acquired", False),
                                   (wait, "target", other), (report["comparison"], "wait_for_copy", False),
                                   (report["platform"], "base_usage", "existing-direct-no-copy")):
            with self.subTest(key=key):
                original = record[key]
                record[key] = value
                atomic_json(self.final, report)
                record[key] = original
                before = files(self.root)
                rejected = self.status(code="invalid_report")
                self.assertIsNone(rejected["cleanup"]["lock_released"])
                self.assertEqual(self.independent(code="invalid_report"), rejected)
                self.assertEqual(files(self.root), before)
        atomic_json(self.final, report)
        self.stand.write_text(self.stand.read_text(encoding="utf-8").replace("excluded-copy", "new-copy"),
                              encoding="utf-8")
        data = self.status()
        self.assertEqual((data["result"], data["freshness"], data["cleanup"]["status"]),
                         ("passed", "stale", "verified"))
        wait["target"] = other
        atomic_json(self.final, report)
        self.status(code="invalid_report")

    def test_unlinked_platform_cannot_verify_cleanup(self):
        report, platform, protocol, save = self.blocked_records()
        del report["platform_protocol"]
        platform["linkage_ok"] = False
        for legacy in (False, True):
            if legacy:
                del report["input_version"]
            for field, foreign in (("run_id", "alien"), ("ert_sha256", "0" * 64)):
                with self.subTest(legacy=legacy, field=field):
                    platform[field] = foreign
                    atomic_json(self.final, report)
                    data = self.status(code="invalid_report")
                    self.assertIsNone(data["cleanup"]["cleanup_verified"])
                    self.assertEqual(data["cleanup"]["status"], "unknown")
                    platform[field] = protocol[field]

    def test_registration_refusal_detached_shutdown(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        for section in (report, platform, protocol):
            section.update(cancelled=True, reason="cancelled")
        platform["open"] = protocol["open"] = dict(registration_wait=dict(acquired=False))
        report["shutdown"].update(status="blocked", server_exit_code=9, others_preserved=False)
        del platform["shutdown"], protocol["shutdown"]
        save()
        self.status(code="invalid_report")

    def test_registration_refusal_requires_consistent_startup(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        for section in (report, platform, protocol):
            section.update(cancelled=True, reason="cancelled")
        startup = dict(schema_version=1, run_id=ID, status="cancelled", events=[])
        opening = platform["open"] = protocol["open"] = dict(registration_wait=dict(acquired=False), startup=startup)
        shutdown = report["shutdown"]
        shutdown.update(status="blocked", server_exit_code=None, others_preserved=False, issues=["server_exit_code"])
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, startup)
        save()
        good = self.status()
        self.assertEqual((good["cancelled"], good["one_c_started"], good["cleanup"]["status"]),
                         (True, False, "verified"))
        for code in (9, 0, False):
            with self.subTest(code=code):
                shutdown["server_exit_code"] = code
                save()
                self.status(code="invalid_report")
        shutdown["server_exit_code"] = None
        opening["startup_s"] = {"ownership": 1.0}
        save()
        with self.subTest(startup_s=True):
            self.status(code="invalid_report")
        del opening["startup_s"]
        for events in (["registration_acquired"], ["debugger_created"], ["registration_acquired", "debugger_created"]):
            for source in ("both", "separate", "embedded"):
                with self.subTest(events=events, source=source):
                    startup["events"] = [dict(stage=stage) for stage in events]
                    if source == "embedded":
                        path.unlink(missing_ok=True)
                    else:
                        atomic_json(path, startup)
                    opening["startup"] = None if source == "separate" else startup
                    save()
                    bad = self.status(code="invalid_report")
                    self.assertIsNone(bad["one_c_started"])
                    self.assertEqual(bad["cleanup"]["status"], "unknown")

    def test_registration_proof_no_ert_activity_before_acquisition(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        for section in (report, platform, protocol):
            section.update(cancelled=True, reason="cancelled")
        opening = platform["open"] = protocol["open"] = dict(registration_wait=dict(acquired=False))
        report["shutdown"].update(status="blocked", server_exit_code=None, others_preserved=False)
        load = platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        ops = protocol["operations"] = [dict(name=name, status="blocked", diagnostics=[], value=None)
                                       for name in ("check", "open", "result")]
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        for origin, key, value in ((opening, "elapsed_s", 1.5), (opening, "elapsed_s", 0),
                                   (load, "status", "passed"), (ops[1], "value", "1"),
                                   (ops[2], "status", "failed"), (ops[0], "diagnostics", [SECRET])):
            with self.subTest(key=key, value=value):
                original = dict(origin)
                origin[key] = value
                save()
                origin.clear()
                origin.update(original)
                data = self.status(code="invalid_report")
                self.assertIsNone(data["one_c_started"])
                self.assertEqual(data["cleanup"]["status"], "unknown")
        for op in [load, *ops]:
            op.update(status="passed")
        for elapsed in (None, 1.5):
            with self.subTest(elapsed=elapsed):
                if elapsed is not None:
                    opening["elapsed_s"] = elapsed
                save()
                self.status(code="invalid_report")

    def test_resume_registration_refusal_excludes_session_timeouts(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        platform["open"] = protocol["open"] = dict(registration_wait=dict(acquired=False))
        shutdown = report["shutdown"]
        shutdown.update(status="blocked", server_exit_code=None, others_preserved=False)
        for native, phase in (("open", "open"), ("session", "total"), ("ownership", "open"),
                              ("debugger-commands", "open"), ("observer-binding", "open"),
                              ("factory-registration", "open"), ("open-base", "open"),
                              ("ert-operation", "calculation"), ("modal-recovery", "calculation"),
                              ("shutdown", "shutdown"), (None, "calculation")):
            with self.subTest(native=native, phase=phase):
                for row in (report, platform, protocol):
                    row.update(cancelled=False, timeout_phase=phase, reason=phase + "_timeout")
                if native is None:
                    protocol.pop("native_timeout_phase", None)
                else:
                    protocol["native_timeout_phase"] = native
                save()
                if native in ("open", "session"):
                    good = self.status()
                    self.assertIs(good["one_c_started"], False)
                    self.assertTrue(good["timed_out"])
                else:
                    data = self.status(code="invalid_report")
                    self.assertIsNone(data["one_c_started"])
                    self.assertEqual(data["cleanup"]["status"], "unknown")
        for row in (report, platform, protocol):
            row.update(timeout_phase="open", reason="open_timeout")
        shutdown["issues"] = ["timeout_phase: debugger-commands"]
        save()
        self.status(code="invalid_report")

    def test_resume_registration_refusal_checks_linked_window(self):
        report, platform, protocol, save = self.blocked_records(configuration=True, runtime="forms")
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        platform["open"] = protocol["open"] = dict(registration_wait=dict(acquired=False))
        snapshot = dict(root=TITLES, present=False)
        platform["base_list"] = protocol["base_list"] = dict(before=snapshot, after=snapshot, unchanged=True)
        report["shutdown"].update(status="blocked", server_exit_code=None, others_preserved=False)
        for section in (report, platform, protocol):
            section.update(reason="open_timeout", timeout_phase="open")
        protocol["native_timeout_phase"] = "open"
        # FormWatcher can stop while waiting for the open marker, leaving only the request.
        request_only = dict(click_requested=None, actions_requested=[])
        self.link_window(report, protocol, save, request_only)
        good = self.status()
        self.assertEqual((good["result"], good["one_c_started"], good["timed_out"], good["cleanup"]["status"]),
                         ("blocked", False, True, "verified"))
        for evidence in (dict(found=True), dict(found=False), dict(run_id="foreign"), dict(steps=[]),
                         dict(error=SECRET), dict(elapsed_s=0), dict(controls=[])):
            with self.subTest(fields=list(evidence)):
                self.link_window(report, protocol, save, request_only | evidence)
                data = self.status(code="invalid_report")
                self.assertIsNone(data["one_c_started"])
                self.assertIsNone(data["platform_checked"])
                self.assertEqual(data["cleanup"]["status"], "unknown")
        self.assertEqual(self.independent(code="invalid_report"), self.status(code="invalid_report"))
        # A stopped session after acquisition can have an inspection, but only its own.
        protocol["open"].pop("registration_wait")
        self.link_window(report, protocol, save, dict(found=True))
        self.assertEqual(self.status()["result"], "blocked")
        self.link_window(report, protocol, save, dict(run_id="foreign", found=True))
        self.status(code="invalid_report")

    def test_stopped_in_registration_queue_still_needs_cleanup(self):
        report, platform, protocol, save = self.blocked_records(configuration=True)
        platform["load"] = protocol["load"] = dict(status="blocked", diagnostics=[])
        report["cancelled"] = platform["cancelled"] = protocol["cancelled"] = True
        report["reason"] = platform["reason"] = protocol["reason"] = "cancelled"
        platform["open"] = protocol["open"] = {"registration_wait": {"acquired": False}}
        base_list = platform["base_list"] = protocol["base_list"] = {"unchanged": True}
        shutdown = report["shutdown"]
        # No process baseline or server exit before acquiring the registration lock.
        shutdown.update(status="blocked", server_exit_code=None, others_preserved=False,
                        issues=["server_exit_code must be zero"])
        self.assertIsNone(suite77._continuation_issue(report, config77.load_stand(self.stand)))
        save()
        data = self.status()
        self.assertEqual((data["result"], data["one_c_started"], data["cleanup"]["status"]),
                         ("blocked", False, "verified"))
        copy = platform["base_copy"]
        for record, key, value in ((base_list, "unchanged", False), (shutdown, "cleanup_verified", False),
                                   (shutdown, "forced_cleanup", True), (copy["lock"], "released", False),
                                   (copy["removal"], "removed", False)):
            with self.subTest(key=key):
                previous = record[key]
                record[key] = value
                save()
                self.assertEqual(self.status()["cleanup"]["status"], "failed")
                record[key] = previous
        del shutdown["cleanup_verified"]
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "unknown")
        shutdown["cleanup_verified"] = True
        for section in (report, platform, protocol):
            section.update(cancelled=False, timeout_phase="open", reason="open_timeout")
        self.assertIsNone(suite77._continuation_issue(report, config77.load_stand(self.stand)))
        save()
        data = self.status()
        self.assertEqual((data["timed_out"], data["one_c_started"], data["cleanup"]["status"]),
                         (True, False, "verified"))
        del base_list["unchanged"]
        base_list["before"] = "a" * 64
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "unknown")

    def test_conflicting_source_check_cannot_verify_cleanup(self):
        report, protocol, save = self.native_records(configuration=True)
        check = report["stages"][-2]["base_copy"]["source_check"]
        for count, differences in ((1, []), (0, [SECRET]), (1, [SECRET])):
            with self.subTest(count=count):
                check.update(count=count, differences=differences)
                save()
                self.status(code="invalid_report")

    def test_partial_output_is_evidence_only_of_the_linked_failed_operation(self):
        write_project(self.root, project_id=SECRET, tests=(("control-42", "failed"),))
        scenario = base_scenario(operations=[{"name": "control-42", "status": "failed", "value": SECRET}])
        report, protocol, save = self.native_records(scenario)
        path = self.folder / "package" / "partial.csv"
        path.parent.mkdir()
        path.write_bytes(b"partial")
        item = file_evidence(path, root=self.folder, complete=False, expected_sha256=sha256_bytes(b"partial"))
        item.update(operation="control-42", package="sample", package_status="FAILED")
        report["result_files"] = report["stages"][2]["result_files"] = [item]
        spec = {k: item[k] for k in ("operation", "package", "package_status", "path", "sha256", "complete")}
        protocol["result_files"] = [spec]
        save()
        data = self.status()
        self.assertEqual((data["result"], data["tests"], data["exit_code"]), ("passed", "passed", 0))
        for key, value in (("operation", "other"), ("sha256", "a" * 64), ("path", "../partial.csv")):
            with self.subTest(key=key):
                previous = item[key]
                item[key] = spec[key] = value
                save()
                self.status(code="invalid_report")
                item[key] = spec[key] = previous
        del spec["operation"]
        save()
        self.status(code="invalid_report")
        spec["operation"] = item["operation"]
        save()
        path.write_bytes(b"changed")
        self.status(code="invalid_report")
        # A linked write failure may leave no file. A claim of absence
        # must not hide a real file or bypass relative path validation.
        item.update(exists=False, size_bytes=0, sha256=None)
        del item["sha256_matches"], spec["sha256"]
        save()
        self.status(code="invalid_report")
        path.unlink()
        self.assertEqual(self.status()["result"], "passed")
        item["path"] = spec["path"] = "../partial.csv"
        save()
        self.status(code="invalid_report")

    def test_partial_file_of_a_successful_operation_blocks(self):
        scenario = base_scenario(result_files=[{"name": "partial.csv", "complete": False, "size_bytes": 7}])
        report, protocol, save = self.native_records(scenario)
        item = report["result_files"][0]
        item["operation"] = protocol["result_files"][0]["operation"] = "control-42"
        # The launcher passed. The executor applied the missing-file rule.
        protocol["status"] = "passed"
        save()
        self.assertEqual(self.status()["result"], "blocked")
        platform = report["stages"][2]
        platform["status"] = report["status"] = "passed"
        report["exit_code"] = 0
        report["stages"][-1] = run77._judge_tests(config77.load_project(self.project), protocol, True).as_dict()
        save()
        self.status(code="invalid_report")

    def test_protocol_must_agree_with_rechecked_files_and_operations(self):
        report, protocol, save = self.native_records(base_scenario(result_files=[{"name": "output", "size_bytes": 12}]))
        self.assertEqual(self.status()["result"], "passed")
        for key, value in (("size", 1), ("size_bytes", 1), ("run_id", "alien"), ("exists", False)):
            with self.subTest(key=key):
                item = protocol["result_files"][0]
                item[key] = value
                save()
                self.status(code="invalid_report")
                protocol["result_files"] = deepcopy(report["result_files"])
        report["stages"][2]["open"] = {"startup": {"run_id": ID, "schema_version": 1, "events": []}}
        save()
        self.status(code="invalid_report")
        report["stages"][2]["open"] = protocol["open"]
        protocol["operations"].insert(0, {"name": "control-42", "status": "failed", "value": SECRET})
        save()
        self.status(code="invalid_report")

    def test_synthetic_platform_records_separate_launch_tests_and_cleanup(self):
        report, protocol, save = self.native_records(configuration=True)
        platform, tests = report["stages"][-2:]
        path = self.folder / "platform-result.json"
        data = self.status()
        self.assertEqual((data["one_c_started"], data["platform_checked"], data["tests"]), (True, True, "passed"))
        self.assertEqual(data["cleanup"]["status"], "verified")
        path.write_bytes(path.read_bytes() + b" ")
        self.status(code="invalid_report")
        protocol["ert_sha256"] = "a" * 64
        save()
        self.status(code="invalid_report")
        protocol["ert_sha256"] = platform["ert_sha256"]
        protocol["run_id"] = "foreign"
        save()
        self.status(code="invalid_report")
        protocol["run_id"] = ID
        report["status"] = platform["status"] = protocol["status"] = "blocked"
        report["exit_code"] = 2
        report["platform_checked"] = platform["platform_checked"] = protocol["platform_checked"] = False
        tests.pop("tests")
        tests["status"] = "skipped"
        shutdown = protocol["shutdown"]
        shutdown["cleanup_verified"] = False
        save()
        data = self.status()
        self.assertIsNone(data["one_c_started"])
        self.assertEqual(data["cleanup"]["status"], "failed")
        trace = {"schema_version": 1, "run_id": ID, "events": [
            {"stage": "server_owned", "ownership_verified": True, "pid": 123}]}
        platform["open"] = protocol["open"] = {"startup": trace}
        shutdown["cleanup_verified"] = True
        del shutdown["others_preserved"]
        save()
        data = self.status()
        self.assertIs(data["one_c_started"], True)
        self.assertIs(data["platform_checked"], False)
        self.assertEqual((data["tests"], data["cleanup"]["status"]), ("skipped", "unknown"))
        shutdown["others_preserved"] = True
        platform["base_copy"]["removal"]["removed"] = False
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "failed")
        platform["base_copy"]["removal"]["removed"] = True
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        platform["base_copy"]["source_check"] = {"unchanged": False, "count": 1, "differences": [SECRET]}
        save()
        self.assertEqual(self.status()["cleanup"]["status"], "failed")

    def test_ping_busy_id_cancel_and_safe_exception(self):
        entered, release = threading.Event(), threading.Event()

        def slow(*args, **kwargs):
            entered.set()
            release.wait(10)
            raise ValueError(SECRET)

        with patch.object(run_status77, "read_status", slow):
            start = self.output.tell()
            call = request(10, "tools/call", name="run-status", arguments={"run_id": ID})
            self.server._handle(call)
            try:
                self.assertTrue(entered.wait(3))
                self.server._handle(request(10, "ping"))
                self.server._handle(request(11, "ping"))
                self.server._handle(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                               "params": {"requestId": 10, "reason": SECRET}}).encode())
            finally:
                release.set()
                self.server._close()
            busy, pong = [json.loads(line) for line in self.output.getvalue()[start:].splitlines()]
            self.assertEqual(busy["error"]["code"], -32600)
            self.assertEqual((pong["id"], pong["result"]), (11, {}))
            result = self.rpc("tools/call", name="run-status", arguments={"run_id": ID})
            self.assertEqual(result["structuredContent"]["code"], "status_unavailable")
            self.assertNotIn(SECRET, str(result) + self.log.getvalue())

    def test_pin_bindings_activation_and_result_exclusion_rechecked(self):
        self.execute()
        self.status()
        data = json.loads(self.config.read_bytes())
        for code, fields in (("version_mismatch", {"version": "99.0.0"}),
                             ("project_unbound", {"bindings": {"lint": "../module.1s"}}),
                             ("stand_missing", {"bindings": {**data["bindings"], "stand": "../absent"}}),
                             ("unsafe_path", {"bindings": {**data["bindings"], "project": "../../outside"}})):
            with self.subTest(code=code):
                atomic_json(self.config, {**data, **fields})
                self.status(code=code)
        atomic_json(self.config, data)
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path=".artifacts/runs"\n')
        with patch.object(project_status77, "_open_fd", wraps=project_status77._open_fd) as opened:
            self.status(code="base_input")
            self.assertNotIn(".artifacts", [call.args[1] for call in opened.call_args_list])
        (self.root / "harness77.txt").unlink()
        self.status(code="disabled")

    def test_pending_starting_is_not_proof_and_no_owner_is_unknown(self):
        self.stand.write_text('schema_version=1\n[stand]\nname="synthetic"\nbackend="native"\n'
                              'launcher="fake"\n[stand.paths]\nexe="fake"\n[stand.base]\npath="excluded-base"\n',
                              encoding="utf-8")
        project = config77.load_project(self.project)
        stand = config77.load_stand(self.stand)
        version = run77._input_version(project, stand)
        self.folder.mkdir(parents=True)
        comparison = dict(schema_version=1, project_sha256=None, stand_sha256=None)
        with run77._progress(self.folder, ID, project, stand, comparison, version) as publish:
            publish("copy-waiting")
            data = self.status()
            self.assertEqual((data["phase"], data["status"]), ("copy-waiting", "active"))
            publish("platform_check")
            # NativeBackend keeps observing the outer open timer even after
            # the launcher publishes more specific startup events.
            observed = self.folder / "observations.jsonl"
            observed.write_bytes(json.dumps({"run_id": ID, "phase": "open"}).encode() + b"\n")
            path = self.folder / "native" / "startup.json"
            path.parent.mkdir()
            atomic_json(path, {"schema_version": 1, "run_id": ID, "waiting_for": "registration", "events": []})
            self.assertEqual(self.status()["phase"], "waiting")
            trace = {"schema_version": 1, "run_id": ID, "events": [{"stage": "debugger_created"}]}
            atomic_json(path, trace)
            data = self.status()
            self.assertEqual((data["stage"], data["phase"]), ("platform_check", "starting"))
            self.assertIsNone(data["one_c_started"])
            self.assertIsNone(data["platform_checked"])
            trace["events"].append({"stage": "server_owned", "pid": 101, "ownership_verified": True})
            atomic_json(path, trace)
            self.assertIs(self.status()["one_c_started"], True)
        owner = self.folder / "run.owner"
        marker = self.folder / "run-progress.json"
        record = json.loads(marker.read_bytes())
        self.assertEqual(self.status()["status"], "interrupted")
        for bad in (None, {"token": 42}, dict(record["owner"], inode=0)):
            atomic_json(marker, dict(record, owner=bad))
            self.assertEqual(self.status()["status"], "unknown")
        atomic_json(marker, record)
        owner.write_bytes(b"0" * 32 + b"\n")
        self.assertEqual(self.status()["status"], "unknown")
        atomic_json(path, dict(trace, run_id="other"))
        self.status(code="invalid_report")

    def test_pending_simulation_preserves_cancel_through_shutdown(self):
        observe = run77.Observations.__call__

        def interrupt(stream, record):
            observe(stream, record)
            if record["phase"] == "shutdown":
                raise InterruptedError

        with patch.object(run77.Observations, "__call__", interrupt), self.assertRaises(InterruptedError):
            self.execute(base_scenario(cancel_at_s=1, duration_s=5))
        self.assertFalse(self.final.exists())
        self.start()
        path = self.folder / "observations.jsonl"
        *earlier, cancel, shutdown = path.read_bytes().splitlines(keepends=True)
        self.assertEqual(json.loads(cancel)["phase"], "cancel")
        self.assertEqual(json.loads(shutdown)["phase"], "shutdown")
        foreign = json.dumps(dict(json.loads(cancel), run_id="foreign")).encode() + b"\n"
        path.write_bytes(b"".join(earlier) + foreign + cancel.rstrip())
        self.assertIsNone(self.status()["cancelled"])
        for tail, phase in ((cancel, "cancel"), (cancel + shutdown, "shutdown")):
            with self.subTest(phase=phase):
                path.write_bytes(b"".join(earlier) + tail)
                data = self.status()
                self.assertEqual((data["status"], data["phase"]), ("interrupted", phase))
                self.assertIs(data["cancelled"], True)
                self.assertIs(data["one_c_started"], False)
                for key in ("result", "tests", "timed_out"):
                    self.assertIsNone(data[key])
                self.assertEqual(self.independent(), data)
        marker = self.folder / "run-progress.json"
        atomic_json(marker, dict(json.loads(marker.read_bytes()), stage="report"))
        data = self.status()
        self.assertIs(data["cancelled"], True)
        self.assertIsNone(data["phase"])

    def test_pending_startup_cancellation_is_independent_of_ownership(self):
        report, platform, protocol, save = self.blocked_records()
        self.final.unlink()
        marker = self.folder / "run-progress.json"
        progress = json.loads(marker.read_bytes())
        progress.update(stage="platform_check", backend="native", input_version=report["input_version"])
        atomic_json(marker, progress)
        path = self.folder / "native" / "startup.json"
        path.parent.mkdir()
        events = [dict(stage="debugger_created", pid=111), dict(stage="server_owned", pid=123,
                  parent_pid=111, ownership_verified=True), dict(stage="proxy_verified", pid=123),
                  dict(stage="initialize_started")]
        for trace, launched in (([], None), (events, True)):
            with self.subTest(launched=launched):
                atomic_json(path, dict(schema_version=1, run_id=ID, status="cancelled", error=SECRET, events=trace))
                data = self.status()
                self.assertEqual(data["status"], "interrupted")
                self.assertIs(data["cancelled"], True)
                self.assertIs(data["one_c_started"], launched)
                for key in ("result", "tests", "platform_checked", "timed_out"):
                    self.assertIsNone(data[key])
                self.assertEqual(data["cleanup"]["status"], "unknown")
                self.assertEqual(data, self.independent())
        atomic_json(path, dict(schema_version=1, run_id="foreign", status="cancelled", events=events))
        self.status(code="invalid_report")

    def print_form_report(self):
        fake_base(self.root / "excluded-base")
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path="excluded-copy"\n')
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\nkeep_copy=true\n[[configuration.print_forms]]\n'
                         'ert="form.ert"\ndocuments=["Документ.Выписка"]\n')
        return self.execute()

    def test_copy_and_installed_print_forms_must_match_the_saved_inputs(self):
        report = self.print_form_report()
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        copy = report["stages"][3]["base_copy"]
        form, = copy["print_forms"]
        for record, key, value in (
            (copy, "source", copy["path"]), (copy, "path", copy["source"]),
            (copy, "source_md_sha256", "b" * 64), (copy, "md_sha256", None),
            (copy, "print_forms", []), (form, "ert_sha256", "a" * 64),
            (form, "ert", "other.ert"), (form, "objects", [SECRET]),
        ):
            with self.subTest(key=key):
                previous = record.pop(key)
                if value is not None:
                    record[key] = value
                atomic_json(self.final, report)
                self.status(code="invalid_report")
                record[key] = previous
        atomic_json(self.final, report)
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('exclude=["new"]\n')
        self.assertEqual(self.status()["freshness"], "stale")

    def test_relative_copy_paths_are_compared_without_visiting_the_base(self):
        profiles = self.root / "profiles"
        profiles.mkdir()
        self.stand = write_sim_stand(profiles, base_scenario(), name=SECRET, base="../excluded-base")
        config = json.loads(self.config.read_bytes())
        config["bindings"]["stand"] = "../profiles/stand.toml"
        atomic_json(self.config, config)
        fake_base(self.root / "excluded-base")
        with self.stand.open("a", encoding="utf-8") as stream:
            stream.write('copy_path="../excluded-copy"\n')
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('[configuration]\n[[configuration.print_forms]]\n'
                         'ert="form.ert"\ndocuments=["Документ.Выписка"]\n')
        report = self.execute()
        self.assertEqual(report["status"], "passed")
        copy = report["stages"][-2]["base_copy"]
        self.assertNotEqual(copy["path"], report["comparison"]["stand"]["copy"])
        self.assertNotEqual(copy["source"], report["comparison"]["stand"]["base"])
        with patch.object(project_status77, "_open_fd", wraps=project_status77._open_fd) as opened:
            data = self.status()
            self.assertEqual((data["result"], data["freshness"], data["cleanup"]["status"]),
                             ("passed", "inputs_match", "verified"))
            binding = report["input_version"].pop("copy_paths_sha256")
            atomic_json(self.final, report)
            self.assertEqual(self.status()["freshness"], "inputs_match")
            report["input_version"]["copy_paths_sha256"] = binding
            atomic_json(self.final, report)
            text = self.stand.read_text(encoding="utf-8").replace("excluded-copy", "new-copy")
            self.stand.write_text(text, encoding="utf-8")
            data = self.status()
            self.assertEqual((data["result"], data["freshness"]), ("passed", "stale"))
            for key in ("path", "source"):
                with self.subTest(key=key):
                    previous = copy[key]
                    copy[key] = dict(previous, sha256="f" * 64)
                    atomic_json(self.final, report)
                    self.status(code="invalid_report")
                    copy[key] = previous
            self.assertFalse({"excluded-base", "excluded-copy", "new-copy"} &
                             {call.args[1] for call in opened.call_args_list})

    def test_kept_copy_and_missing_evidence(self):
        report = self.print_form_report()
        self.assertEqual(report["status"], "passed")
        with patch.object(project_status77, "_open_fd", wraps=project_status77._open_fd) as opened:
            result = self.status()
            self.assertEqual(result["freshness"], "inputs_match")
            self.assertEqual(result["cleanup"]["status"], "verified")
            self.assertFalse({"excluded-base", "excluded-copy"} & {call.args[1] for call in opened.call_args_list})
        target = self.folder / "configuration" / "1Cv7.MD"
        copy = report["stages"][3]["base_copy"]
        del copy["lock"]
        atomic_json(self.final, report)
        cleanup = self.status()["cleanup"]
        self.assertEqual((cleanup["status"], cleanup["copy_kept"]), ("unknown", True))
        self.assertIsNone(cleanup["copy_removed"])
        copy["lock"] = {"released": False}
        atomic_json(self.final, report)
        self.assertEqual(self.status()["cleanup"]["status"], "failed")
        copy["lock"]["released"] = True
        atomic_json(self.final, report)
        data = self.status()["cleanup"]
        self.assertIsNone(data["lock_released"])
        self.assertEqual(data["status"], "unknown")
        copy["lock"]["lock"] = copy["path"]["name"] + ".lock"
        atomic_json(self.final, report)
        self.assertEqual(self.status()["cleanup"]["status"], "verified")
        target.unlink()
        self.status(code="invalid_report")
