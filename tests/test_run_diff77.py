"""Offline comparison of application results emitted by run."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import cli
from stage4_fixtures import base_scenario, run, write_project, write_sim_stand
from test_structured77 import EXPECTED, LABELS


class RunDiffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="h77-run-diff-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def report(self, case, value, *, project_id="services", extra_test=False):
        folder = self.root / case
        project = write_project(folder, project_id=project_id, tests=[("readiness", "passed")])
        text = project.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 2")
        operations = [{"name": "readiness", "status": "passed"}]
        labels = ", ".join(f"'{path}' = '{label}'" for path, label in LABELS.items())
        for name in ("verify", "extra") if extra_test else ("verify",):
            text += (f"\n[[platform.tests]]\nname = '{name}'\ncommand = '{name}'\nexpect = 'passed'\n"
                     f"expect_json = '''{json.dumps(EXPECTED)}'''\njson_labels = {{{labels}}}\n")
            operations.append({"name": name, "status": "passed", "value": json.dumps(value)})
        project.write_text(text, encoding="utf-8")
        stand = write_sim_stand(folder, base_scenario(operations=operations))
        return Path(run(project, stand, folder / "runs")["run_dir"]) / "run.json"

    def command(self, before, after, *options):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = cli.main(["run-diff", str(before), str(after), "--format", "json", *options])
        if code == 2:
            self.assertEqual(stdout.getvalue(), "")
            return code, json.loads(stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        return code, json.loads(stdout.getvalue())

    def test_two_posting_changes_and_two_identical_runs(self):
        regression = deepcopy(EXPECTED)
        regression["entries"][0]["amount"] = "10"
        regression["entries"][1]["amount"] = "20"
        baseline = self.report("baseline", EXPECTED)
        broken = self.report("regression", regression)
        fixed = self.report("fixed", EXPECTED)
        fixed.parent.rename(self.root / "relocated")
        snapshots = {path: path.read_bytes() for folder in (baseline.parent, broken.parent)
                     for path in folder.rglob("*.json")}

        code, changed = self.command(baseline, broken)
        self.assertEqual((code, changed["before"]["run_status"], changed["after"]["run_status"]), (1, "passed", "failed"))
        self.assertEqual(changed["difference_count"], 2)
        self.assertEqual([(row["path"], row["before"], row["after"]) for row in changed["differences"]],
                         [("/entries/0/amount", "30", "10"), ("/entries/1/amount", "40", "20")])
        self.assertEqual(changed["differences"][0]["label"], LABELS["/entries/0/amount"])
        self.assertEqual(changed["before"]["result"], "structured/test-0002.actual.json")

        code, unchanged = self.command(baseline, self.root / "relocated/run.json")
        self.assertEqual((code, unchanged["status"], unchanged["differences"]), (0, "passed", []))
        self.assertEqual({path: path.read_bytes() for path in snapshots}, snapshots)

    def test_selects_named_test_and_checks_project_identity(self):
        baseline = self.report("baseline", EXPECTED, extra_test=True)
        fixed = self.report("fixed", EXPECTED, extra_test=True)
        other = self.report("other", EXPECTED, project_id="other")
        code, error = self.command(baseline, fixed)
        self.assertEqual(code, 2)
        self.assertIn("--test", error["error"])
        code, selected = self.command(baseline, fixed, "--test", "extra")
        self.assertEqual((code, selected["test"], selected["before"]["result"]),
                         (0, "extra", "structured/test-0003.actual.json"))
        code, error = self.command(baseline, other, "--test", "verify")
        self.assertEqual(code, 2)
        self.assertIn("должны совпадать", error["error"])

    def test_refuses_modified_or_unlinked_result(self):
        baseline = self.report("baseline", EXPECTED)
        fixed = self.report("fixed", EXPECTED)
        result = fixed.parent / "structured/test-0002.actual.json"
        result.write_bytes(result.read_bytes().replace(b'"30"', b'"32"'))
        code, error = self.command(baseline, fixed)
        self.assertEqual((code, error["status"]), (2, "blocked"))
        self.assertIn("SHA-256", error["error"])
        report = json.loads(fixed.read_bytes())
        tests = next(stage["tests"] for stage in report["stages"] if stage["stage"] == "tests")
        tests[1]["structured"]["result"]["path"] = "../baseline/structured/test-0002.actual.json"
        fixed.write_text(json.dumps(report), encoding="utf-8")
        code, error = self.command(baseline, fixed)
        self.assertEqual(code, 2)
        self.assertIn("ссылка", error["error"])


if __name__ == "__main__":
    unittest.main()
