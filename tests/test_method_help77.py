"""Task 129. Attribute the exact call to a specific owner and source."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from harness77 import cli, method_help77
from test_mcp77 import Client


class MethodHelpTests(unittest.TestCase):
    def test_real_mcp_platform_and_external_sources(self):
        with tempfile.TemporaryDirectory() as directory:
            client = Client(directory)
            try:
                for name, owner, version, count, source, kind in (
                        ("findbycode", "Справочник", "7.70.027", 2, "1cv7Lang.als", "platform"),
                        ("Compile", "ВыполняемыйМодуль", "2.5.0.7", 0, "Source/ExecuteModule.cpp", "addin"),
                        ("добавитьглобальныймодуль", "Сервис", "2.0.5.197", 1, "FormEx/Service.cpp", "addin")):
                    answer = client.call("method-help", dict(name=name, owner=owner.lower()))
                    self.assertFalse(answer["isError"])
                    result = answer["structuredContent"]
                    self.assertEqual(json.loads(answer["content"][0]["text"]), result)
                    self.assertEqual(result["status"], "found")
                    self.assertFalse(result["platform_checked"])
                    row, = result["matches"]
                    self.assertEqual(row["owner"], owner)
                    self.assertEqual(row["availability"], "not_checked")
                    self.assertEqual(row["signatures"][0]["params"], count)
                    self.assertEqual([row["source"][k] for k in ("version", "name", "kind")],
                                     [version, source, kind])
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(cli.main(["method-help", name, "--owner", owner]), 0)
                    self.assertEqual(json.loads(out.getvalue()), result)
                missing = client.call("method-help", {"name": "МетодВосемьТри77"})
                self.assertFalse(missing["isError"])
                self.assertEqual(missing["structuredContent"]["status"], "unsupported")
                self.assertTrue(client.call("method-help", {"name": "Compile", "path": "."})["isError"])
            finally:
                client.close()

    def test_ambiguous_method_does_not_collapse_arity_or_language(self):
        result = method_help77.read_help(None, None, {"name": "НайтиПоКоду"})
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual({r["owner"]: r["signatures"][0]["params"] for r in result["matches"]},
                         {"Справочник": 2, "Счет": 1})
        self.assertEqual(method_help77.find("НайтиПоКоду", "Документ"), [])
        self.assertEqual(method_help77.find("Execute", "Запрос")[0]["name"], "Выполнить")
        self.assertEqual(method_help77.find("Execute", "ВыполняемыйМодуль")[0]["name"], "ВыполнитьМодуль")
        self.assertIn('"Первый"', method_help77.find("AddValue", "СписокЗначений")[0]["example"]["text"])

    def test_invalid_arguments_and_revoked_launcher(self):
        for args in (None, {}, {"name": []}, {"name": " "}, {"name": "Foo", "owner": None}):
            self.assertEqual(method_help77.read_help(None, None, args)["code"], "invalid_arguments")
        with tempfile.TemporaryDirectory() as directory:
            # Windows runners can supply TEMP through an 8.3 alias rejected before the marker check.
            root = Path(directory).resolve()
            report = method_help77.read_help(root, "config.json", {"name": "Compile"})
            self.assertEqual(report["code"], "disabled")
