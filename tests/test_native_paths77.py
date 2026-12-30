import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness77 import cli, native77, run77, suite77
from harness77.config77 import load_stand
from stage4_fixtures import write_project
from test_mcp77 import Client


class NativePathsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = write_project(self.root / "Мой проект")
        self.stand = self.root / "stand.toml"
        self.stand.write_text('schema_version=1\n[stand]\nname="stand"\nbackend="native"\n'
                              'launcher="form_launcher77.py"\n[stand.paths]\nexe="missing"\n'
                              '[stand.base]\npath="base"\ncopy_path="copy"\n', encoding="utf-8")
        self.suite = self.root / "suite.toml"
        self.suite.write_text('schema_version=1\n[suite]\nid="paths"\n[[scenarios]]\nid="first"\n'
                              'project="Мой проект/project.toml"\n', encoding="utf-8")
        self.bad = self.root / "нельзя сюда"
        self.bad.mkdir()

    def test_path_rules(self):
        for part in ("a b", "ёж", "test;log", 'a"b', "x\ty", "x" * 141):
            self.assertFalse(native77._debugger_path(Path(part)))
        self.assertTrue(native77._debugger_path(Path("a-1/test-2")))
        self.assertIsNone(native77.debugger_workspace(load_stand(self.stand), Path("a-1/test-2")))

    def test_preflight_precedes_copy_and_no_cleanup_is_inferred_after_launch(self):
        stand = load_stand(self.stand)
        with patch("tempfile.gettempdir", return_value=str(self.bad)), \
                patch("harness77.basecopy77.acquire") as lock, patch("harness77.basecopy77.copy") as copy, \
                patch("harness77.native77.subprocess.Popen") as start:
            stage, _, _ = run77._platform_stage(stand, {}, "run", self.bad, None, None, None, None,
                                                 configuration={"path": "built.MD"})
            lock.assert_not_called()
            copy.assert_not_called()
            start.assert_not_called()
        self.assertTrue(native77.path_refusal(stage.as_dict()))
        report = {"stages": [stage.as_dict()]}
        self.assertIsNone(suite77._continuation_issue(report, stand))
        report["stages"][0]["linkage_ok"] = True
        self.assertIn("cleanup", suite77._continuation_issue(report, stand))

    def test_temporary_directory_is_separate_published_and_removed_on_failure(self):
        stand = load_stand(self.stand)
        workspaces = []

        def launch(*args, **kwargs):
            work = args[3]
            workspaces.append(work)
            self.assertNotEqual(work, self.bad)
            (work / "native").mkdir()
            (work / "native/startup.json").write_bytes(b"{}")
            (work / "platform-result.json").write_bytes(b'{"status":"failed"}')
            return run77.Stage("platform_check", required=True).finish("failed"), {}, None

        with patch("harness77.native77._debugger_path", side_effect=lambda p: p != self.bad), \
                patch("harness77.run77._launch_stage", side_effect=launch):
            stage, _, _ = run77._platform_stage(stand, {}, "run", self.bad, None, None, None, None)
        self.assertEqual(stage.status, "failed")
        self.assertTrue(stage.details["temporary_output_removed"])
        self.assertFalse(workspaces[0].exists())
        self.assertEqual((self.bad / "native/startup.json").read_bytes(), b"{}")
        self.assertEqual((self.bad / "platform-result.json").read_bytes(), b'{"status":"failed"}')

    def test_blocked_path_reaches_cli_and_mcp_suite_summaries(self):
        args = {"suite": str(self.suite), "stand": str(self.stand), "output_root": str(self.bad)}
        out = io.StringIO()
        with patch("tempfile.gettempdir", return_value=str(self.bad)), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["suite", "--suite", args["suite"], "--stand", args["stand"],
                                       "--output-root", str(self.bad), "--suite-id", "cli"]), 2)
        with patch.dict(os.environ, TMPDIR=str(self.bad), TEMP=str(self.bad), TMP=str(self.bad)):
            client = Client(self.root)
            self.addCleanup(client.close)
            client.request("initialize", {"protocolVersion": "2025-06-18"})
            client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = client.call("suite", dict(args, suite_id="mcp"))
        self.assertTrue(result["isError"])
        for summary in (json.loads(out.getvalue()), result["structuredContent"]["stdout"]):
            self.assertEqual(summary["exit_code"], 2)
            self.assertIn("native_output_path:", summary["reason"])
            self.assertIn(str(self.bad), summary["reason"])
            self.assertIn("ASCII", summary["reason"])
            self.assertNotIn("cleanup", summary["reason"])
            suite = json.loads((Path(summary["suite_dir"]) / "suite.json").read_bytes())
            row, = suite["scenarios"]
            self.assertEqual(row["reason"], summary["reason"])
            self.assertFalse(row["platform_checked"])
            self.assertFalse((Path(suite["runs_dir"]) / row["run_id"] / "native").exists())
        self.assertFalse((self.root / "copy").exists())
