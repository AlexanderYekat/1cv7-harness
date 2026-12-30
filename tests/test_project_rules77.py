import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from harness77 import __version__, handoff77, project_rules77, suite77
from harness77.config77 import load_stand
from stage4_fixtures import base_scenario, write_project, write_sim_stand


RULE = dict(id="day", scope="За месяц", decision="Включить последний день", reason="Граница отчёта",
            example="31 января внутри, 1 февраля снаружи", test="last-day", expected="30|40")


class RulesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name).resolve() / "Отчёт"
        self.project = write_project(root, tests=[dict(name="last-day", command="verify", expect="passed",
                                                       expect_value=RULE["expected"])])
        stand = write_sim_stand(root, base_scenario(operations=[
            {"name": "verify", "status": "passed", "value": "30|40"}]), base="excluded")
        (root / "harness77.txt").touch()
        (root / ".harness77").mkdir()
        config = {"schema_version": 1, "version": __version__, "sha256": "a" * 64,
                  "bindings": {"project": "../project.toml", "stand": "../stand.toml"}}
        (root / ".harness77/config.json").write_text(json.dumps(config), encoding="utf-8")
        self.suite = root / "suite.toml"
        self.suite.write_text('schema_version=1\n[suite]\nid="s"\n[[scenarios]]\nid="january"\n'
                              'project="project.toml"\n', encoding="utf-8")
        result = suite77.execute(suite77.load_suite(self.suite), load_stand(stand), output_root=root / ".artifacts")
        self.run_id = result["scenarios"][0]["run_id"]
        self.report = Path(result["suite_dir"]) / "suite.json"
        self.assertEqual(result["status"], "passed", result["reason"])

    def fresh(self, *args, code=0):
        env = dict(os.environ, HARNESS77_LOCAL_CONFIG="", PYTHONPATH=str(Path(project_rules77.__file__).parents[1]))
        proc = subprocess.run([sys.executable, "-B", "-m", "harness77", "project-rules", *args],
                              cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout)

    def test_new_process_handoff_and_changes(self):
        (self.root / "rule.json").write_text(json.dumps(RULE), encoding="utf-8")
        saved = self.fresh("--record", "rule.json", "--run-id", self.run_id)
        self.assertEqual(saved, self.fresh())
        rule, = saved["rules"]
        self.assertTrue(rule["applicable"])
        self.assertFalse(rule["evidence"]["platform_checked"])
        self.assertEqual(rule["evidence"]["run_id"], self.run_id)
        self.assertTrue(rule["evidence"]["input_version"]["project_sha256"])
        self.assertEqual(rule["profile"], "project.toml")
        self.assertEqual(rule["decision"], RULE["decision"])
        summary = handoff77.summarize(self.report, workspace=self.root, current_suite=self.suite,
                                      current_stand=self.root / "stand.toml")
        self.assertEqual(summary["project_rules"], saved)
        for file, old, new in ((self.project, b"30|40", b"40|30"), (self.root / "module.1s", b"42", b"43"),
                               (self.root / "scenario.json", b"30|40", b"40|30")):
            with self.subTest(file=file):
                previous = file.read_bytes()
                file.write_bytes(previous.replace(old, new))
                stale = self.fresh(code=1)
                self.assertEqual(stale["status"], "recheck")
                self.assertFalse(stale["rules"][0]["applicable"])
                self.assertEqual(stale["rules"][0]["reason_to_recheck"], "inputs_changed")
                file.write_bytes(previous)

    def test_other_project_and_changed_rule_never_inherit_a_decision(self):
        project_rules77.record(self.root, RULE, self.run_id)
        other = self.root.parent / "other" / self.root.name
        shutil.copytree(self.root, other)
        self.assertEqual(project_rules77.inspect(other)["status"], "blocked")
        self.assertEqual(project_rules77.inspect(other)["rules"], [])
        registry = self.root / project_rules77.FILE
        data = json.loads(registry.read_bytes())
        data["rules"]["day"]["rule"]["decision"] = "Исключить последний день"
        registry.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(project_rules77.inspect(self.root)["status"], "recheck")
        project_rules77.record(self.root, RULE, self.run_id, replace=True)
        self.assertEqual(project_rules77.inspect(self.root)["status"], "current")

    def test_only_verified_named_expectations_can_be_saved(self):
        for rule, run_id in ((dict(RULE, expected="70"), self.run_id), (dict(RULE, test="other"), self.run_id),
                             (RULE, "unknown"), (RULE, "../escape"), (dict(RULE, example=""), self.run_id)):
            with self.subTest(rule=rule, run_id=run_id), self.assertRaises(ValueError):
                project_rules77.record(self.root, rule, run_id)
        self.assertEqual(project_rules77.inspect(self.root)["status"], "empty")
        project_rules77.record(self.root, RULE, self.run_id)
        (self.root / ".artifacts/runs" / self.run_id / "run.json").write_bytes(b"{}")
        self.assertFalse(project_rules77.inspect(self.root)["rules"][0]["applicable"])
        with self.assertRaises(ValueError):
            project_rules77.record(self.root, RULE, self.run_id, replace=True)
