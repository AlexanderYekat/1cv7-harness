"""History and handoff behavior on real suite, run, and copy-lock reports."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from harness77 import basecopy77, handoff77, history77, md77, run77, suite77
from harness77.config77 import load_stand
from harness77.report77 import atomic_json, file_evidence

from stage4_fixtures import DEFAULT_DEADLINES, base_scenario, write_project, write_sim_stand
from test_run77_configuration import fake_base


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="history-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.base = fake_base(self.root / "base")
        self.copy = self.root / "test-copy"
        self.project = write_project(self.root / "project", deadlines={**DEFAULT_DEADLINES, "open_timeout_s": 0.25})
        md77.extract(self.base / "1Cv7.MD", self.root / "modules")
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('\n[configuration]\nmodules = "../modules"\n')
        self.manifest = self.root / "suite.toml"
        self.manifest.write_text('schema_version = 1\n[suite]\nid = "consumer"\n'
                                 '[[scenarios]]\nid = "posting"\nproject = "project/project.toml"\n', encoding="utf-8")
        scenario = base_scenario()
        scenario["open"] = {"duration_s": 0.01, "samples": 1}
        self.stand_path = write_sim_stand(self.root, scenario, base="base")
        with self.stand_path.open("a", encoding="utf-8") as stream:
            stream.write('copy_path = "test-copy"\n')
        self.output = self.root / "reports"

    def suite(self, identifier, *, runner=None):
        return suite77.execute(suite77.load_suite(self.manifest), load_stand(self.stand_path), output_root=self.output,
                               suite_id=identifier, wait_for_copy=True, runner=runner)

    def test_compares_outcomes_and_sums_repeated_measured_copy_contention(self):
        passed = self.suite("passed")
        self.assertEqual(passed["status"], "passed", passed.get("reason"))
        basecopy77.acquire(self.copy, "owner")
        try:
            first = self.suite("first-block")
            second = self.suite("second-block")
        finally:
            self.assertTrue(basecopy77.release(self.copy, "owner"))
        self.assertEqual((first["reason"], second["reason"]), ("open_timeout", "open_timeout"))
        changed = self.project.parent / "module.1s"
        changed.write_text("Сообщить(43);\n", encoding="utf-8")
        self.suite("changed-input")
        report = history77.analyze([self.output])
        self.assertEqual(report["attempts"], 4)
        self.assertEqual(len(report["comparable_groups"]), 1)
        self.assertEqual(len(report["uncompared"]), 1)
        self.assertEqual([(x["before"]["status"], x["after"]["status"]) for x in report["outcome_changes"]],
                         [("passed", "blocked")])
        self.assertEqual({x["reason_code"]: x["count"] for x in report["blocked"]}, {"copy_wait_open_timeout": 2})
        wait, = report["stand_wait"]
        self.assertEqual(wait["target"]["name"], "test-copy")
        self.assertEqual(wait["measured_attempts"], 2)
        measured = []
        for attempt in wait["attempts"]:
            source = Path(attempt["attempt"]["run_report"])
            original = json.loads(source.read_bytes())
            stage = next(row for row in original["stages"] if row["stage"] == "platform_check")
            measured.append(stage["base_copy"]["wait"]["contention_elapsed_s"])
            self.assertTrue(Path(attempt["attempt"]["suite_report"]).is_file())
        self.assertEqual(wait["total_wait_s"], round(sum(measured), 3))
        self.assertGreater(wait["total_wait_s"], 0)

    def test_old_timing_and_unverified_links_do_not_become_comparison_evidence(self):
        basecopy77.acquire(self.copy, "owner")
        try:
            old = self.suite("legacy")
        finally:
            self.assertTrue(basecopy77.release(self.copy, "owner"))
        suite_path = Path(old["suite_dir"]) / "suite.json"
        row = old["scenarios"][0]
        run_path = (suite_path.parent / row["report"]["path"]).resolve()
        run = json.loads(run_path.read_bytes())
        del run["comparison"], run["duration_s"], old["revision"], old["finished_revision"]
        stage = next(row for row in run["stages"] if row["stage"] == "platform_check")
        wait = stage["base_copy"]["wait"]
        del wait["contended"], wait["contention_elapsed_s"], wait["target"]
        atomic_json(run_path, run)
        link = row["report"]["path"]
        row["report"] = {**file_evidence(run_path, complete=True), "path": link}
        atomic_json(suite_path, old)
        report = history77.analyze([suite_path])
        self.assertEqual(report["stand_wait"][0]["unmeasured_attempts"], 1)
        self.assertIsNone(report["stand_wait"][0]["total_wait_s"])
        self.assertEqual(report["comparable_groups"], [])
        self.assertIsNone(handoff77.summarize(suite_path)["revision"])
        run_path.write_bytes(run_path.read_bytes() + b" ")
        report = history77.analyze([suite_path])
        self.assertEqual(report["stand_wait"], [])
        self.assertIn("differs from the suite evidence", report["issues"][0]["reason"])
        handoff = handoff77.summarize(suite_path)
        self.assertEqual(handoff["scenarios"][0]["evidence"]["status"], "report_unverified")

    @unittest.skipUnless(shutil.which("git"), "Git revision capture requires Git")
    def test_handoff_rechecks_current_inputs_even_when_the_head_is_the_same(self):
        def git(*args):
            # patch.dict restores empty Git config values in os.environ even when
            # the native Windows environment cannot represent that restoration.
            result = subprocess.run(["git", "-C", str(self.root), *args], env=os.environ.copy(),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        git("init", "--template=", "-q")
        (self.root / ".gitignore").write_text("reports/\ntest-copy.lock*\n", encoding="utf-8")
        git("add", ".")
        git("-c", "user.name=Harness History Test", "-c", "user.email=history@example.invalid", "commit", "-qm", "base")
        basecopy77.acquire(self.copy, "owner")
        try:
            report = self.suite("blocked")
        finally:
            self.assertTrue(basecopy77.release(self.copy, "owner"))
        suite_path = Path(report["suite_dir"]) / "suite.json"
        handoff = handoff77.summarize(suite_path, workspace=self.root)
        self.assertEqual(handoff["revision"]["commit"], git("rev-parse", "HEAD"))
        self.assertEqual(handoff["workspace"]["revision_status"], "same_clean_commit")
        self.assertEqual(handoff["last_checked_step"]["stage"], "build")
        self.assertEqual(handoff["remaining"][0]["problem"]["stage"], "platform_check")
        self.assertEqual(handoff["scenarios"][0]["evidence"]["status"], "current")
        (self.project.parent / "module.1s").write_text("Сообщить(43);\n", encoding="utf-8")
        changed = handoff77.summarize(suite_path, workspace=self.root)
        self.assertEqual(changed["workspace"]["revision_status"], "dirty_worktree")
        self.assertEqual(changed["scenarios"][0]["evidence"]["status"], "inputs_changed")
        self.assertTrue(changed["scenarios"][0]["evidence"]["stand_matches"])

    def test_slowdowns_link_comparable_attempts(self):
        # Separate aggregation from machine noise with measured-duration examples.
        for index, duration in enumerate((10.0, 12.0)):
            def runner(*args, **kwargs):
                report = run77.execute(*args, **kwargs)
                report["duration_s"] = duration
                atomic_json(Path(report["run_dir"]) / "run.json", report)
                return report

            self.suite(f"sample-{index}", runner=runner)
        report = history77.analyze([self.output])
        slowdown, = report["slowdowns"]
        self.assertEqual((slowdown["increase_s"], slowdown["increase_percent"]), (2.0, 20.0))
        self.assertEqual(slowdown["after"]["suite_id"], "sample-1")
        self.assertEqual(history77.analyze([self.output], min_slowdown_percent=21)["slowdowns"], [])
