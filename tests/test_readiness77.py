import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import readiness77
from harness77.config77 import load_project
from harness77.suite77 import load_suite


class ReadinessTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.snapshot = self.root / "модуль.1s"
        self.snapshot.write_bytes(b"test source")
        self.digest = hashlib.sha256(self.snapshot.read_bytes()).hexdigest()
        self.proof = self.root / "check.json"
        self.proof.write_text('{"checks":[{"correct":true}],"a/b~c":null}', encoding="utf-8")

    def manifest(self, baseline="", stock="", configured="", *, exclusions="", action="completed", stock_rev="rev"):
        path = self.root / "measurement.toml"
        path.write_text(f'''schema_version = 1
profile_version = 1
[project]
id = "consumer"
revision = "rev"
[[project.inputs]]
role = "source"
path = "модуль.1s"
sha256 = "{self.digest}"
{exclusions}
[[phases]]
id = "baseline"
revision = "rev"
package_source = "none"
{baseline}
[[phases]]
id = "stock"
revision = "{stock_rev}"
package_source = "published"
package_version = "0.18.0"
package_sha256 = "{self.digest}"
[phases.action]
status = "{action}"
command = "harness77 connect --directory . --format json"
link = "check.json"
reason = "Recorded connection result."
{stock}
[[phases]]
id = "configured"
revision = "rev"
package_source = "local_build"
package_version = "0.18.0"
[phases.owner]
elapsed_minutes = 14.5
changes = ["project.toml", "expected.json"]
{configured}
''', encoding="utf-8")
        return path

    @staticmethod
    def check(criterion, status="passed", link="check.json"):
        return f'''[phases.checks.{criterion}]
status = "{status}"
reason = "Observed result."
command = "harness77 lint"
link = "{link}"
'''

    def test_unknown_stays_applicable_and_80_percent_unlocks_next_level(self):
        added = ("offline-lint", "agent-guide", "pinned-package", "diagnostic-report")
        report = readiness77.assess(self.manifest(stock="".join(map(self.check, added))))
        baseline, stock, configured = report["measurements"]
        self.assertEqual([phase["achieved_level"] for phase in (baseline, stock, configured)], [1, 2, 1])
        level = stock["levels"][0]
        self.assertEqual((level["passed"], level["applicable"], level["no_data"]), (4, 5, 1))
        self.assertTrue(level["threshold_met"])
        self.assertEqual(set(report["comparisons"][0]["stock_package_gains"]), set(added))
        self.assertEqual(report["comparisons"][1]["regressions"], [])
        self.assertEqual(set(report["comparisons"][1]["evidence_lost"]), set(added))
        self.assertEqual(configured["owner"]["elapsed_minutes"], 14.5)
        self.assertIsNone(configured["checks"]["source-input"]["evidence"])

    def test_empty_gate_stops_progression_even_after_passing_later_level(self):
        profile = readiness77.load_profile()
        exclusions = "[exclusions]\n" + "\n".join(
            criterion["id"] + ' = "Outside project scope."' for criterion in profile["levels"][0]["criteria"])
        later = "".join(self.check(criterion["id"]) for criterion in profile["levels"][1]["criteria"])
        stock = readiness77.assess(self.manifest(stock=later, exclusions=exclusions))["measurements"][1]
        self.assertIsNone(stock["levels"][0]["threshold_met"])
        self.assertEqual(stock["levels"][0]["applicable"], 0)
        self.assertTrue(stock["levels"][1]["threshold_met"])
        self.assertEqual(stock["achieved_level"], 1)
        self.assertEqual(stock["checks"]["source-input"]["reason"], "Outside project scope.")

    def test_regression_and_recovery_have_distinct_provenance(self):
        check = self.check("offline-lint")
        failed = self.check("offline-lint", "failed")
        report = readiness77.assess(self.manifest(baseline=check, stock=failed, configured=check))
        regression, recovery = report["comparisons"]
        change, = regression["changes"]
        self.assertEqual(regression["regressions"], ["offline-lint"])
        self.assertEqual(change["before"]["evidence"]["package_version"], "none")
        self.assertEqual(change["after"]["evidence"]["package_version"], "0.18.0")
        self.assertEqual(change["after"]["evidence"]["link"], "check.json")
        self.assertEqual(recovery["first_passes"], [])
        self.assertFalse(recovery["changes"][0]["regression"])

    def test_blocked_connection_does_not_block_assessment_or_claim_package_gain(self):
        report = readiness77.assess(self.manifest(stock=self.check("source-input"), action="blocked"))
        self.assertEqual(report["measurements"][1]["action"]["status"], "blocked")
        self.assertEqual(report["comparisons"][0]["first_passes"], ["source-input"])
        self.assertEqual(report["comparisons"][0]["stock_package_gains"], [])

    def test_json_observation_checks_types_and_keeps_missing_evidence(self):
        check = '''[phases.checks.agent-guide]
command = "harness77 lint"
link = "check.json"
pointer = "/checks/0/correct"
equals = true
[phases.checks.diagnostic-report]
command = "harness77 lint"
link = "check.json"
pointer = "/checks/0/correct"
equals = 1
[phases.checks.pinned-package]
command = "harness77 lint"
link = "check.json"
pointer = "/checks/1"
equals = true
[phases.checks.stand-doctor]
command = "harness77 doctor"
link = "check.json"
pointer = "/a~1b~0c"
equals = "null"
'''
        absent = self.check("source-input", link="missing.json")
        stock = readiness77.assess(self.manifest(stock=check + absent))["measurements"][1]
        self.assertEqual(stock["checks"]["agent-guide"]["status"], "passed")
        self.assertEqual(stock["checks"]["diagnostic-report"]["status"], "failed")
        self.assertEqual(stock["checks"]["pinned-package"]["status"], "no_data")
        self.assertEqual(stock["checks"]["stand-doctor"]["status"], "failed")
        self.assertEqual(stock["checks"]["source-input"]["evidence"]["availability"], "missing")
        evidence = stock["checks"]["agent-guide"]["evidence"]
        self.assertEqual(evidence["verification"], "json")
        self.assertEqual(evidence["sha256"], hashlib.sha256(self.proof.read_bytes()).hexdigest())

    def test_exclusions_and_revision_are_shared_and_inputs_verified(self):
        with self.assertRaisesRegex(ValueError, "differs from project.revision"):
            readiness77.assess(self.manifest(stock_rev="unrelated"))
        with self.assertRaisesRegex(ValueError, "already excluded"):
            readiness77.assess(self.manifest(stock=self.check("source-input"),
                                             exclusions='[exclusions]\nsource-input = "No source."'))
        path = self.manifest()
        self.snapshot.write_bytes(b"other source")
        with self.assertRaisesRegex(ValueError, "differs from its SHA-256"):
            readiness77.assess(path)

    def test_factory_separate_and_cli_deterministic(self):
        manifest = self.manifest(stock='[phases.factory]\nlevel = 4\nlink = "check.json"')
        first, second = self.root / "readiness.json", self.root / "again.json"
        for output in (first, second):
            self.assertEqual(readiness77.main([str(manifest), "--format", "json", "--output", str(output)]), 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        report = json.loads(first.read_bytes())
        baseline, stock, configured = report["measurements"]
        self.assertEqual(baseline["factory"]["status"], "no_data")
        self.assertEqual(stock["factory"]["level"], 4)
        self.assertEqual(stock["achieved_level"], 1)
        self.assertEqual(configured["factory"]["status"], "no_data")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(readiness77.main([str(manifest), "--output", str(first)]), 2)

    def test_templates_extracted_and_native_profiles_parse(self):
        destination = self.root / "к шаблонам"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(readiness77.main(["--templates", str(destination)]), 0)
        self.assertTrue((destination / "portable-ci.yml").is_file())
        self.assertTrue((destination / "measurement.toml").is_file())
        for name in ("application-project.toml", "application-ert.toml"):
            (destination / "expected.json").write_text("{}", encoding="utf-8")
            (destination / "steps.json").write_text('[{"reopen":true}]', encoding="utf-8")
            for fixture in ("reader.1s", "fixture.1s"):
                (destination / fixture).write_text('Возврат "1";', encoding="utf-8")
            project = load_project(destination / name)
            self.assertTrue(project.uses_base_copy)
            self.assertEqual(project.tests[-1]["expect_json"], "{}")
        self.assertEqual(load_suite(destination / "application-suite.toml").scenarios[0].scenario_id, "posting")
