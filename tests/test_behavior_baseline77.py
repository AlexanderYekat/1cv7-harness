import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness77 import behavior_baseline77 as behavior


def evidence():
    def answer(kind, target, row=None, **facts):
        return dict(kind=kind, target=target, row=row, status="passed", round_trip=facts)

    steps = [
        answer("click", "Записать"), answer("click", "ОК"),
        dict(answer("dialog", "Провести документ?"), button="Да"),
        dict(answer("reopen", "reopen", reopen_return="1", reopen_same="1"), closed_before_reopen=True,
             reopened={"found": True, "parent": {"hwnd": 321}}),
        dict(answer("check", "Комментарий"), state={"text": "Тест"}),
        answer("value", "Комментарий", value="Тест"), answer("rows", 2, rows=2)]
    for row, values in enumerate([("3", "10", "30"), ("2", "20", "40")], 1):
        for field, value in zip(("Количество", "Стоимость", "Сумма"), values):
            steps.append(answer("value", field, row, value=value))
    steps.append(answer("total", "Сумма", total="70"))
    protocol = {"operations": [{"name": "result", "steps": steps}, {
        "name": "verify", "value": "1|Тест|2|3:10:30;2:20:40;|1|2|43>40:3:30;43>40:2:40;"}]}
    version = {key + "_sha256": "a" * 64 for key in
               ("stand", "project", "source", "template", "profile", "stand_profile")}
    status = dict(backend="native", status="completed", platform_checked=True, result="passed", tests="passed",
                  input_version=dict(version, harness77_version="0.18.0"), one_c_started=True, code=None,
                  cleanup=dict(status="verified", copy_removed=True, lock_released=True, others_preserved=True,
                               source_unchanged=True), freshness="inputs_match")
    report = dict(inputs=dict(project_id="example", parameters=dict(form_object=behavior.FORM,
                  fixture_setup="setup", fixture_verify="reader")), platform=dict(platform_version="7.70.027"),
                  comparison=dict(wait_for_copy=False), deadlines={}, started_at="start", duration_s=123,
                  configuration={"sha256": "b" * 64}, artifact={"sha256": "c" * 64})
    return status, report, protocol


class BehaviorTests(unittest.TestCase):
    def setUp(self):
        self.status, self.report, self.protocol = evidence()
        self.ops = self.protocol["operations"]
        self.steps = self.ops[0]["steps"]
        mocked = patch.object(behavior.run_status77, "read_run", return_value=(self.status, self.report, self.protocol))
        mocked.start()
        self.addCleanup(mocked.stop)
        self.first = behavior.snapshot(None, "one")
        self.second = behavior.snapshot(None, "two")
        self.second["duration_s"] = 150

    def test_same_total_changed_first_row_and_posting(self):
        reference = behavior.baseline(self.first, self.second)
        self.assertEqual(reference["observed_changes"], ["run_id", "duration_s"])
        self.assertEqual(behavior.compare(reference, behavior.snapshot(None, "third")), [])
        self.steps[7]["round_trip"]["value"] = "5"
        self.steps[8]["round_trip"]["value"] = "6"
        self.ops[1]["value"] = "1|Тест|2|5:6:30;2:20:40;|1|2|43>40:5:30;43>40:2:40;"
        candidate = behavior.snapshot(None, "changed")
        self.assertEqual(candidate["values"]["Итого"], self.first["values"]["Итого"])
        self.assertEqual([r["field"] for r in behavior.compare(reference, candidate)],
                         ["Строка[1].Количество", "Строка[1].Стоимость", "Проводка[1]"])
        with self.assertRaisesRegex(ValueError, "повторяемость"):
            behavior.baseline(self.first, candidate)

    def test_unverified_or_incomplete_cannot_pass(self):
        for key, bad in (("backend", "simulation"), ("one_c_started", None), ("platform_checked", False),
                         ("freshness", "stale"), ("tests", "skipped"), ("cleanup", {"status": "unknown"})):
            with self.subTest(key=key), patch.dict(self.status, {key: bad}), self.assertRaises(ValueError):
                behavior.snapshot(None, "unconfirmed")
        with patch.dict(self.steps[3]["round_trip"], reopen_same="0"), self.assertRaisesRegex(ValueError, "ссылке"):
            behavior.snapshot(None, "wrong")
        with patch.dict(self.ops[1], value="document not found"), self.assertRaisesRegex(ValueError, "проведение"):
            behavior.snapshot(None, "absent")
        with patch.dict(self.ops[1], value=None), self.assertRaisesRegex(ValueError, "независимого чтения"):
            behavior.snapshot(None, "missing-reader")
        with patch.dict(self.steps[-1], round_trip={}), self.assertRaisesRegex(ValueError, "Сумма после открытия"):
            behavior.snapshot(None, "missing-total")
        del self.steps[9]
        with self.assertRaisesRegex(ValueError, "Сумма, строка 1"):
            behavior.snapshot(None, "missing")

    def test_repeated_id_different_inputs_and_forged_policy(self):
        with self.assertRaisesRegex(ValueError, "номера"):
            behavior.baseline(self.first, self.first)
        with patch.dict(self.second["input_version"], project_sha256="d" * 64), self.assertRaises(ValueError):
            behavior.baseline(self.first, self.second)
        reference = deepcopy(behavior.baseline(self.first, self.second))
        reference["policy"]["allowed_business_changes"] = ["Итого"]
        with self.assertRaisesRegex(ValueError, "условий"):
            behavior.compare(reference, behavior.snapshot(None, "changed"))

    def test_external_reference_only_and_tamper_detection(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()) as out:
            root = Path(directory) / "project"
            root.mkdir()
            reference = Path(directory) / "reviewer.json"
            args = ["--directory", str(root), "--baseline"]
            record = ["--record", "one", "two"]
            self.assertEqual(behavior.main([*args, str(root / "bad.json"), *record]), 2)
            self.assertFalse((root / "bad.json").exists())
            args.append(str(reference))
            self.assertEqual(behavior.main(args + record), 0)
            self.assertEqual(behavior.main(args + record), 2)
            self.assertEqual(behavior.main(args + ["--compare", "third"]), 0)
            data = json.loads(reference.read_bytes())
            data["runs"][0]["values"]["Итого"] = "71"
            reference.write_text(json.dumps(data), encoding="utf-8")
            self.assertEqual(behavior.main(args + ["--compare", "third"]), 2)
            self.assertIn("контрольную сумму", out.getvalue())
