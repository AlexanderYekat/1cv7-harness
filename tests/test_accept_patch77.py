import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness77 import accept_patch77 as review
from harness77.report77 import sha256_bytes, sha256_file


MODULE = "md/Документ/Тест/МодульДокумента.1s"
ORIGINAL = "А = 0;\r\nСумма = Цена;\r\n".encode()
PROJECT = '''
schema_version = 1
[project]
id = "document"
[build]
source = "probe.1s"
template = "form.ert"
[configuration]
modules = "md"
[deadlines]
open_timeout_s = 10
calculation_timeout_s = 10
cancel_timeout_s = 10
shutdown_timeout_s = 10
total_timeout_s = 60
[[platform.tests]]
name = "postings"
command = "verify"
expect = "passed"
expect_value = "30"
'''


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.ref = self.base / "owner"
        self.plan = self.base / "plan.json"
        self.output = self.base / "check"
        self.patch = self.base / "patch.json"
        self.module = self.ref / MODULE
        self.module.parent.mkdir(parents=True)
        self.module.write_bytes(ORIGINAL)
        (self.ref / "stand.toml").write_text(f'''
schema_version = 1
[stand]
name = "native"
backend = "native"
[stand.base]
path = {json.dumps((self.base / "base").as_posix())}
copy_path = {json.dumps((self.base / "copy").as_posix())}
[stand.pinned]
"1Cv7.MD" = "{'b' * 64}"
''', encoding="utf-8")
        (self.ref / "form.ert").write_bytes(b"template")
        (self.ref / "probe.1s").write_bytes(b"probe")
        (self.ref / "open.toml").write_text(PROJECT, encoding="utf-8")
        (self.ref / "hidden.toml").write_text(PROJECT.replace("30", "35"), encoding="utf-8")
        self.change = dict(file=MODULE, sha256=sha256_bytes(ORIGINAL), old="Цена", new="Итог")
        self.patch.write_text(json.dumps(self.change), encoding="utf-8")
        self.stand = self.enterContext(patch.object(review.history_inputs77, "stand_digest", return_value="a" * 64))
        self.issued = self.enterContext(patch.object(review.run77, "execute", side_effect=self.execute))
        self.reader = self.enterContext(patch.object(review.run_status77, "read_review_run", side_effect=self.read))
        self.profiles = ["open.toml", "hidden.toml"]
        self.pin = review.seal(self.ref, self.profiles, MODULE, 2, self.plan)["pin"]
        self.reports = {}
        self.fault = None

    def execute(self, project, stand, deadlines, *, output_root, run_id):
        expected = project.tests[0]["expect_value"]
        actual = "30" if self.fault == "special" else expected
        status = "passed" if actual == expected else "failed"
        report = {"run_id": run_id, "status": status, "configuration": {"sha256": "c" * 64},
                  "platform_protocol": {"sha256": "d" * 64},
                  "stages": [{"stage": "tests", "tests": [dict(project.tests[0], value=actual,
                                                               expectation_met=actual == expected)]}]}
        self.reports[run_id] = (report, review.history_inputs77.project_digest(project))
        return report

    def read(self, root, run_id):
        issued, version = self.reports[run_id]
        status = dict(status="completed", backend="native", run_id=run_id, one_c_started=True, platform_checked=True,
                      result=issued["status"], tests=issued["status"], freshness="inputs_match",
                      input_version=dict(project_sha256=version, stand_sha256=self.stand.return_value),
                      cleanup=dict(status="verified", lock_released=True, source_unchanged=True,
                                   copy_removed=True, others_preserved=True))
        saved = issued.copy()
        if self.fault == "stale":
            saved["run_id"] = "another"
        if self.fault == "swapped":
            saved["status"] = "failed"
        if self.fault == "copy":
            status["cleanup"]["copy_removed"] = False
        if self.fault == "stand":
            status["input_version"]["stand_sha256"] = "0" * 64
        if self.fault == "simulation":
            status["backend"] = "simulation"
        if self.fault == "skipped":
            status["tests"] = "skipped"
        if self.fault == "unchecked":
            status["platform_checked"] = False
        if self.fault == "tampered":
            (root / "project.toml").write_text(PROJECT.replace("30", "99"), encoding="utf-8")
        return status, saved, {"run_id": run_id}

    def invoke(self, code, *, before=False, pin=None):
        args = ["check", "--plan", str(self.plan), "--pin", pin or self.pin, "--output", str(self.output)]
        args += ["--before"] if before else ["--patch", str(self.patch), "--patch-sha256", sha256_file(self.patch)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(review.main(args), code, out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["status"], ["passed", "failed", "blocked"][code])
        return report

    def test_clean_projects_one_edit_and_new_ids(self):
        report = self.invoke(0)
        self.assertEqual(len(self.reports), 2)
        self.assertEqual(self.module.read_bytes(), ORIGINAL)
        for n, case in enumerate(self.profiles, 1):
            dest = self.output / str(n)
            self.assertEqual((dest / MODULE).read_bytes(), ORIGINAL.replace("Цена".encode(), "Итог".encode()))
            self.assertEqual((dest / "project.toml").read_bytes(), (self.ref / case).read_bytes())
            self.assertFalse((dest / "hidden.toml").exists())
        self.assertEqual(json.loads((self.output / "review.json").read_bytes()), report)
        self.invoke(2)
        self.assertEqual(self.issued.call_count, 2)

    def test_special_case_fails_hidden_document(self):
        self.fault = "special"
        result = self.invoke(1)
        self.assertEqual([c["status"] for c in result["cases"]], ["passed", "failed"])
        self.assertEqual(result["cases"][1]["failed_tests"], ["postings"])

    def test_before_is_explicit_and_does_not_apply_a_patch(self):
        self.assertTrue(self.invoke(0, before=True)["before"])
        self.assertEqual((self.output / "1" / MODULE).read_bytes(), ORIGINAL)

    def test_reference_and_plan_replacement_block_before_execution(self):
        self.invoke(2, pin="0" * 64)
        self.module.write_bytes(b"changed")
        self.invoke(2)
        self.module.write_bytes(ORIGINAL)
        (self.ref / "hidden.toml").write_text(PROJECT, encoding="utf-8")
        self.invoke(2)
        self.issued.assert_not_called()

    def test_modified_or_extra_test_and_protocol_cannot_be_submitted(self):
        for i, change in enumerate([dict(file="hidden.toml"), dict(file="../" + MODULE), dict(new="а\nб"),
                                    dict(old="А"), dict(sha256="c" * 64), dict(tests=[]), {"run.json": {}}]):
            with self.subTest(change=change):
                self.output = self.base / str(i)
                self.patch.write_text(json.dumps(dict(self.change, **change)), encoding="utf-8")
                self.invoke(2)
        self.issued.assert_not_called()

    def test_duplicate_fields_and_null_are_not_before(self):
        for raw in ('{"file":"hidden.toml",' + json.dumps(self.change)[1:], 'null'):
            self.patch.write_text(raw, encoding="utf-8")
            self.invoke(2)
        self.issued.assert_not_called()

    def test_no_continuation_without_verified_evidence_and_cleanup(self):
        for index, fault in enumerate(["stale", "swapped", "copy", "stand", "tampered",
                                       "simulation", "skipped", "unchecked"]):
            with self.subTest(fault=fault):
                self.fault = fault
                self.output = self.base / ("check-" + fault)
                result = self.invoke(2)
                self.assertEqual(result["stage"], "evidence")
                self.assertEqual(self.issued.call_count, index + 1)
                self.assertEqual(json.loads((self.output / "review.json").read_bytes()), result)

    def test_unapproved_edit_does_not_reserve_output(self):
        self.patch.write_bytes(b"{}")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = review.main(["check", "--plan", str(self.plan), "--pin", self.pin,
                                "--output", str(self.output), "--patch", str(self.patch), "--patch-sha256", "0" * 64])
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["stage"], "check")
        self.assertFalse(self.output.exists())
        self.issued.assert_not_called()

    def test_seal_rejects_non_native_or_incomplete_cases(self):
        second = self.base / "second.json"
        def seal():
            review.seal(self.ref, self.profiles, MODULE, 2, second)

        with self.assertRaises(FileExistsError):
            review.seal(self.ref, self.profiles, MODULE, 2, self.plan)
        with self.assertRaises(ValueError):
            review.seal(self.ref, self.profiles, MODULE, 2, self.ref / "plan.json")
        scenario = self.ref / "open.toml"
        for bad in (PROJECT.replace('command = "verify"', 'command = "other"'),
                    PROJECT.replace('[configuration]', '[configuration]\nkeep_copy = true')):
            scenario.write_text(bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                seal()
        scenario.write_text(PROJECT, encoding="utf-8")
        stand = self.ref / "stand.toml"
        stand.write_text(stand.read_text("utf-8").replace('backend = "native"',
                         'backend = "simulation"\nscenario = "input.json"'), encoding="utf-8")
        with self.assertRaises(ValueError):
            seal()
        self.assertFalse(second.exists())

    def test_runner_refusal_is_reported_and_never_continues(self):
        self.issued.side_effect = None
        self.issued.return_value = dict(status="blocked", reason="copy_busy")
        result = self.invoke(2)
        self.assertEqual((result["reason"], result["stage"]), ("copy_busy", "run"))
        self.issued.assert_called_once()
        self.reader.assert_not_called()

    def test_no_trust_in_changed_stand_or_existing_output(self):
        self.stand.return_value = "1" * 64
        self.invoke(2)
        self.issued.assert_not_called()

    def test_hard_link_or_extra_file_in_reference_blocks(self):
        extra = self.ref / "run.json"
        extra.write_bytes(b"{}")
        self.invoke(2)
        extra.unlink()
        os.link(self.module, self.base / "alias")
        self.invoke(2)
        self.issued.assert_not_called()
