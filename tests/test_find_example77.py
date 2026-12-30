"""Task 131. Only matching pairs of approved MD and ERT/source bytes are searchable."""

from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from harness77 import cli, example_runs77, find_example77, run_status77
from test_lint77 import make_ert
from test_mcp77 import Client
from test_project_links77 import configuration, project, OWNER, ERT, BODY


def run(run_id, raw, md=None):
    status = dict(run_id=run_id, status="completed", backend="native", result="passed", tests="passed",
                  freshness="inputs_match", one_c_started=True, platform_checked=True,
                  cleanup={"status": "verified"}, input_version={"source_sha256": "1"*64})
    report = dict(run_id=run_id, configuration={"sha256": sha256(md or configuration()).hexdigest()},
                  artifact={"sha256": sha256(raw).hexdigest()}, platform_protocol={"sha256": "2"*64})
    return status, report, {"status": "passed"}


class FindExampleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.run_id = str(uuid4())
        self.folder = self.root / "runs" / self.run_id
        self.proof = run(self.run_id, make_ert(ERT))
        with patch.object(run_status77, "read_review_run", return_value=self.proof):
            self.md, self.ert, self.draft = project(self.root, example_runs=[self.folder])
        self.config = self.root / ".harness77/config.json"

    def read(self, query="как в соседнем отчёте", **args):
        return find_example77.read_examples(self.root, None, dict(query=query, **args))

    def test_mcp_cross_tool_chain_with_live_replacement(self):
        client = Client(self.root)
        self.addCleanup(client.close)
        method, = client.call("method-help", {"name": "Write", "owner": "Документ"})["structuredContent"]["matches"]
        links = client.call("project-links", {"owner": OWNER})["structuredContent"]
        args = dict(query="как в соседнем отчёте " + method["name_en"], owner=OWNER, version=links["version"])
        response = client.call("find-example", args)
        self.assertFalse(response["isError"], response)
        report = response["structuredContent"]
        self.assertEqual(report, json.loads(response["content"][0]["text"]))
        self.assertEqual(report, find_example77.read_examples(self.root, None, args))
        self.assertEqual(report["status"], "found")
        self.assertFalse(report["platform_checked"])
        example, = report["matches"]
        self.assertEqual(example["evidence"]["run_id"], self.run_id)
        self.assertEqual(example["evidence"]["scope"], "report")
        self.assertEqual(example["source"]["file"], self.ert.name)
        self.assertEqual(example["source"]["routine"], "Сформировать")
        self.assertIn("Копия.Записать()", example["text"])
        self.assertEqual(example["matched"], ["write"])
        self.assertEqual(example["gap_count"], 1)
        self.assertEqual(example["gaps"][0]["code"], "dynamic_name")
        self.assertIn("ГлобальныйМодуль.Итог77", {item["target"] for item in example["dependencies"]})
        call, = [d for d in example["dependencies"] if d["kind"] == "method"]
        self.assertEqual(call["help"], {"owner": "Документ", "name": "Записать"})
        self.assertNotIn(str(self.root), str(report))
        self.assertNotIn("ИзЧерновика", str(report))
        self.assertTrue(client.call("find-example", dict(args, path=self.ert.name))["isError"])
        self.ert.write_bytes(make_ert(ERT.replace("Итог77()", "99")))
        self.assertEqual(client.call("find-example", args)["structuredContent"]["code"], "input_changed")
        self.assertEqual(self.read()["matches"], [])

    def test_foreign_md_and_stale_source_are_excluded_even_with_identical_names(self):
        self.assertEqual(self.read()["match_count"], 1)
        self.assertEqual(self.read("НесуществующийМетод")["status"], "no_match")
        self.assertEqual(self.read("как в соседнем отчёте", owner="Справочник.Договоры")["matches"], [])
        self.md.write_bytes(configuration(BODY.replace("Итог77()", "123")))
        foreign = self.read()
        self.assertEqual(foreign["status"], "no_match")
        self.assertEqual(foreign["excluded"]["other_md"], 1)
        self.assertNotIn("Сформировать", str(foreign))
        self.md.write_bytes(configuration())
        self.ert.write_bytes(make_ert(ERT + "\n// edit"))
        self.assertEqual(self.read()["matches"], [])
        self.assertEqual(self.read()["excluded"]["source_mismatch"], 2)

    def test_cli_bounds_and_revocation(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["find-example", "Итог77", "--project", str(self.root)]), 0)
        before = self.read("Итог77")
        self.assertEqual(json.loads(out.getvalue()), before)
        self.assertEqual(self.read(limit=1024)["code"], "limit_too_small")
        self.assertEqual(self.read(offset=1)["code"], "version_required")
        config = json.loads(self.config.read_text("utf-8"))
        config["example_runs"] = []
        self.config.write_text(json.dumps(config), "utf-8")
        self.assertEqual(self.read(version=before["version"])["code"], "input_changed")
        self.assertEqual(self.read()["matches"], [])
        (self.root / "harness77.txt").unlink()
        self.assertEqual(self.read()["code"], "disabled")

    def test_rank_verified_source_and_read_second_example_on_same_version(self):
        # The text must be the exact source used to build the recorded artifact.
        code = ('Процедура ИнойОтчёт()\n' + ' Сообщить("Итог77");\n' * 12
                + ' Т = Итог77();\nКонецПроцедуры')
        self.draft.write_text(code, "utf-8")
        config = json.loads(self.config.read_text("utf-8"))
        source_run = run(str(uuid4()), make_ert(code))
        source_run[0]["input_version"]["source_sha256"] = sha256(self.draft.read_bytes()).hexdigest()
        with patch.object(run_status77, "read_run", return_value=source_run):
            config["example_runs"].extend(example_runs77.capture(
                [self.root / ".artifacts" / "runs" / source_run[0]["run_id"]]))
        self.config.write_text(json.dumps(config), "utf-8")
        report = self.read("ИнойОтчёт Итог77")
        self.assertEqual(report["match_count"], 2)
        first, second = report["matches"]
        self.assertEqual(first["source"]["file"], self.draft.name)
        self.assertTrue(first["partial"])
        self.assertIn("Т = Итог77();", first["text"])
        self.assertLessEqual(len(first["text"].splitlines()), 10)
        self.assertEqual(second["source"]["file"], self.ert.name)
        page = self.read("ИнойОтчёт Итог77", limit=2600)
        self.assertEqual(page["next_offset"], 1)
        more = self.read("ИнойОтчёт Итог77", version=page["version"], offset=1)
        self.assertEqual(more["matches"], [second])
        self.draft.write_text(code + " ", "utf-8")
        self.assertEqual(self.read("ИнойОтчёт")["matches"], [])
        self.assertEqual(self.read("Итог77")["matches"], [second])

    def test_ignored_comments_and_strings_and_no_paths(self):
        self.assertEqual(self.read("Копия")["matches"], [])
        self.assertEqual(self.read("Сообщить")["status"], "found")
        self.assertEqual(self.read("Итог77")["match_count"], 1)
        text = 'Процедура Отчёт()\nСообщить("C:\\data\\file");\nКонецПроцедуры'
        self.ert.write_bytes(make_ert(text))
        config = json.loads(self.config.read_text("utf-8"))
        config["example_runs"][0]["ert_sha256"] = sha256(self.ert.read_bytes()).hexdigest()
        self.config.write_text(json.dumps(config), "utf-8")
        self.assertEqual(self.read()["excluded"]["redacted"], 1)
        self.assertEqual(self.read()["matches"], [])

    def test_unconfirmed_native_run_and_malformed_receipt_refused(self):
        status, report, protocol = self.proof
        for change in ({"result": "failed"}, {"freshness": "stale"}, {"backend": "simulation"},
                       {"tests": "skipped"}, {"cleanup": {"status": "unknown"}}, {"platform_checked": False}):
            with patch.object(run_status77, "read_review_run", return_value=(dict(status, **change), report, protocol)):
                with self.assertRaises(ValueError):
                    example_runs77.capture([self.folder])
        data = json.loads(self.config.read_text("utf-8"))
        data["example_runs"][0]["source_sha256"] = None
        self.config.write_text(json.dumps(data), "utf-8")
        self.assertEqual(self.read()["code"], "examples_invalid")
