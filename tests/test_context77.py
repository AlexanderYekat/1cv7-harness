"""Read-only MD context, snapshot, and narrow text edit acceptance."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness77 import __version__, context77, ert_module as ert, form77, md77, schema77
from test_lint77_context import make_cfb, module
from test_md77 import streams_of
from test_md77_forms import DOCUMENT, DIALOG, with_table
from test_schema77 import DOC_MODULE, HANDLERS, SPEC, fixture


LABEL = "Статус КМ"
OWNER = "Документ.ЧекККМ"
FUNCTION = "ПолучитьСтатусПроверкиМарки"


def marking(root):
    template, folder, md = root / "template.MD", root / "plan", root / "built.MD"
    template.write_bytes(fixture())
    spec = json.loads(SPEC.read_text("utf-8"))
    spec["template_sha256"] = hashlib.sha256(template.read_bytes()).hexdigest()
    source = folder / DOC_MODULE
    source.parent.mkdir(parents=True)
    source.write_text(HANDLERS, "utf-8")
    (folder / schema77.PROJECT).write_text(json.dumps(spec), "utf-8")
    md77.build(template, folder, md)
    return md


def custom(*, two=False, malformed=False, absent=False, body=None, wrong=False, formula="Рассчитать()"):
    streams = {}
    docs = ["Documents"]
    for i, name in enumerate(["Продажа", "ВозвратТовара"] if two else ["Продажа"]):
        doc, field = str(711 + i), str(852 + i)
        attr = "КодПозиции" if not i else "ИнойКод"
        docs.append([doc, name, "", "", ["Table Fields", [field, attr, "", "", "S", "44", "0", "0"]]])
        dialog = ert.parse_dialog(with_table(DIALOG))
        browser = schema77.section(dialog, "Browser")
        browser[1] = "1"
        static = ["4", LABEL, "72", "STATIC", "45", "", formula, "Результат", "0", "2", "80", "0"]
        stored = ["1", "Код", "75", "1CEDIT", "82", "", "", attr, "999" if wrong else field, "1", "10", "0"]
        browser[-1] = ["Fixed", static + ["0"] * (9 if malformed else 10), stored + ["0"] * 10]
        folder = "Document/Document_Number" + doc + "/WorkBook/"
        streams[folder + ert.DIALOG_STREAM] = ert.encode_dialog(form77.serialize_dialog(dialog))
        if not absent:
            streams[folder + ert.MODULE_STREAM] = module(body or
                f"Функция Рассчитать()\r\n    Возврат {attr};\r\nКонецФункции\r\n")
    tree = [["MainDataContDef", "960", "10011", "7120"], ["TaskItem", ["1", "Учебная", "1"]], docs]
    streams["Metadata/Main MetaData Stream"] = ert.encode_dialog(schema77.stream_text(tree))
    return make_cfb(streams)


class ContextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def project(self):
        data = marking(self.root).read_bytes()
        self.project_dir = self.root / "test"
        self.project_dir.mkdir()
        self.md = self.project_dir / "test.MD"
        self.md.write_bytes(data)
        home = self.project_dir / ".harness77"
        home.mkdir()
        self.config = home / "config.json"
        self.config.write_text(json.dumps(dict(schema_version=1, sha256="a"*64, version=__version__,
                                               bindings={"lint": "../test.MD"})), "utf-8")
        (self.project_dir / "harness77.txt").touch()
        return data

    def rpc(self, query, **params):
        requests = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                     "params": {"name": "context", "arguments": dict(query=query, **params)}}]
        data = "".join(json.dumps(r) + "\n" for r in requests)
        proc = subprocess.run([sys.executable, "-B", "-m", "harness77", "mcp"], cwd=self.project_dir,
                              env=dict(os.environ, HARNESS77_LOCAL_CONFIG=str(self.config)), timeout=30,
                              input=data, encoding="utf-8", capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        response = json.loads(proc.stdout.splitlines()[1])["result"]
        self.assertNotIn(str(self.root).casefold(), json.dumps(response, ensure_ascii=False).replace("\\\\", "\\").casefold())
        self.assertNotIn(query, proc.stderr)
        value = response["structuredContent"]
        self.assertEqual(json.loads(response["content"][0]["text"]), value)
        self.assertEqual(response["isError"], bool(value["code"]))
        return value

    def test_fresh_stdio_mcp_reads_only_output_md(self):
        data = self.project()
        unchanged = {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.project_dir.rglob("*") if p.is_file()}
        status = self.rpc(LABEL)
        self.assertEqual(status["status"], "found", status)
        self.assertEqual(status["version"], hashlib.sha256(data).hexdigest())
        self.assertFalse(status["platform_checked"])
        self.assertEqual(status["matches"][0]["binding"], "computed")
        self.assertEqual(status["matches"][0]["formula"], FUNCTION + "()")
        self.assertEqual(status["matches"][0]["name"], "СтатусМарки")
        self.assertNotIn("Нет марки", str(status))
        field, = status["fields"]
        self.assertEqual((field["address"], field["type"], field["length"], field["part"], field["access"]),
                         (OWNER + ".МаркаBase64", "string", 191, "Table Fields", "read"))
        self.assertEqual((field["source"]["routine"], field["source"]["line"]), (FUNCTION, 2))
        target = status["calls"][0]["target"]
        self.assertEqual((target["routine"], target["line"], target["end_line"]), (FUNCTION, 1, 3))
        self.assertTrue(any(r.get("owner") == "Справочник.Номенклатура" for r in status["out_of_scope"]))
        version = status["version"]
        quantity = self.rpc("Количество", owner=OWNER, version=version)
        self.assertEqual(quantity["version"], version)
        self.assertEqual(quantity["matches"][0]["binding"], "stored")
        self.assertEqual([c["name"] for c in quantity["calls"]], ["Сумма", "ПредложитьСканирование"])
        self.assertEqual([c["resolution"] for c in quantity["calls"]], ["unresolved", "local"])
        self.assertEqual(quantity["fields"], [])
        procedure = self.rpc(LABEL, owner=OWNER, routine=FUNCTION, version=version)
        self.assertIn('"Нет марки", "Введена"', procedure["routine"]["text"])
        self.assertNotIn("Предложить", str(procedure))
        self.assertEqual(unchanged, {p: (p.stat().st_mtime_ns, p.read_bytes())
                                     for p in self.project_dir.rglob("*") if p.is_file()})
        self.md.write_bytes(custom())
        self.assertEqual(self.rpc(LABEL, version=version)["code"], "input_changed")

    def test_other_names_numbers_order_and_ambiguous_caption(self):
        data = custom(two=True)
        match = context77.lookup(data, LABEL)
        self.assertEqual(match["status"], "ambiguous")
        self.assertEqual({m["owner"] for m in match["matches"]}, {"Документ.Продажа", "Документ.ВозвратТовара"})
        single = context77.lookup(data, "результат", owner="документ.продажа")
        self.assertEqual(single["calls"][0]["target"]["routine"], "Рассчитать")
        self.assertEqual(single["fields"][0]["address"], "Документ.Продажа.КодПозиции")
        self.assertNotIn("ИнойКод", str(single))
        self.assertNotIn("ВозвратТовара", str(single))
        self.assertNotIn("МаркаBase64", str(single))
        self.assertEqual(context77.lookup(data, "КодПозиции")["matches"][0]["binding"], "stored")

    def test_gaps_are_explicit(self):
        for args, query, code in [
            (dict(malformed=True), LABEL, "unknown_browser"),
            (dict(absent=True), LABEL, "missing_or_ambiguous_module"),
            (dict(formula='ПолучитьАтрибут("Код" + Имя)'), LABEL, "dynamic_address"),
            (dict(wrong=True), "Код", "unverified_binding"),
            (dict(body="Функция Рассчитать()\nВозврат Объект.ПолучитьАтрибут(Имя);\nКонецФункции"),
             LABEL, "dynamic_address")]:
            with self.subTest(code=code):
                report = context77.lookup(custom(**args), query)
                self.assertIn(code, [g["code"] for g in report["gaps"]], report)
                self.assertEqual(report["fields"], [])
                if code == "dynamic_address":
                    self.assertTrue(report["gaps"][0]["argument_line"])
                if code == "unverified_binding":
                    self.assertEqual(report["matches"][0]["binding"], "unverified")

    def test_scope_no_false_reads(self):
        body = ('Функция Рассчитать(КодПозиции)\n// КодПозиции\n'
                'Возврат КодПозиции + "КодПозиции";\nКонецФункции')
        self.assertEqual(context77.lookup(custom(body=body), LABEL)["fields"], [])
        body = 'Функция Рассчитать()\nКодПозиции = "КодПозиции";\nВозврат КодПозиции;\nКонецФункции'
        result = context77.lookup(custom(body=body), LABEL)
        self.assertEqual([f["access"] for f in result["fields"]], ["assignment", "read"])

    def test_dynamic_name_reports_assignment_without_resolving_it(self):
        body = ('Функция Рассчитать()\nИмя = "Код" + Вид;\n'
                'Возврат ПолучитьАтрибут(Имя);\nКонецФункции')
        gap, = context77.lookup(custom(body=body), LABEL)["gaps"]
        self.assertEqual(gap["possible_assignment_lines"], [2])
        self.assertEqual(gap["source"]["routine"], "Рассчитать")
        self.assertEqual(gap["argument_line"], 3)

    def test_literal_path_in_formula_is_not_a_default_fact(self):
        data = custom(formula=r'Рассчитать("C:\private\local.txt")')
        report = context77.lookup(data, LABEL)
        self.assertNotIn("private", str(report))
        self.assertEqual(report["calls"][0]["name"], "Рассчитать")
        self.assertEqual(report["gaps"][0]["code"], "redacted_formula")

    def test_continuation_bounds_and_read_only(self):
        data = custom(body="Функция Рассчитать()\n" + "// Длинный текст\n" * 200 +
                           "Возврат КодПозиции;\nКонецФункции")
        with patch.object(form77, "serialize_dialog", side_effect=AssertionError), \
             patch.object(schema77, "browser_change", side_effect=AssertionError):
            full = context77.lookup(data, LABEL)
            self.assertEqual(full, context77.lookup(data, LABEL))
        args = dict(version=full["version"], owner="Документ.Продажа", routine="Рассчитать")
        for options in ({}, args):
            offset, combined, snippets = 0, {k: [] for k in context77.SECTIONS}, []
            while offset is not None:
                page = context77.lookup(data, LABEL, **dict(options, version=full["version"]),
                                        offset=offset, limit=1024)
                self.assertIsNone(page["code"], page)
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 1024)
                for key in combined:
                    combined[key].extend(page[key])
                if page["routine"]:
                    snippets.append(page["routine"]["text"])
                self.assertTrue(page["next_offset"] is None or page["next_offset"] > offset)
                offset = page["next_offset"]
            if options:
                self.assertEqual("".join(snippets), context77.lookup(data, LABEL, **args)["routine"]["text"])
            else:
                self.assertEqual(combined, {k: full[k] for k in combined})
        self.assertEqual(context77.lookup(data, LABEL, offset=1)["code"], "version_required")
        self.assertEqual(context77.lookup(data, LABEL, limit=True)["code"], "invalid_arguments")
        self.assertEqual(context77.lookup(custom(), LABEL, **args)["code"], "input_changed")

    def test_permission_and_path_denials(self):
        self.project()
        read = lambda **kw: context77.read_context(self.project_dir, None, dict(query=LABEL, **kw))
        self.assertEqual(read(md="elsewhere.MD")["code"], "invalid_arguments")
        self.assertEqual(read(routine=FUNCTION, owner=OWNER)["code"], "version_required")
        self.assertEqual(read()["status"], "found")
        os.link(self.md, self.root / "alias")
        self.assertEqual(read()["code"], "unsafe_path")
        (self.project_dir / "harness77.txt").unlink()
        self.assertEqual(read()["code"], "disabled")

    def test_only_returned_text_changed_in_rebuilt_snapshot(self):
        data = self.project()
        first = context77.lookup(data, LABEL)
        target = first["calls"][0]["target"]
        snippet = context77.lookup(data, LABEL, owner=target["owner"], routine=target["routine"],
                                   version=first["version"])["routine"]["text"]
        draft, updated = self.root / "edit", self.root / "edited.MD"
        md77.extract(self.md, draft)
        text_path = draft / DOC_MODULE
        text = text_path.read_text("utf-8")
        self.assertIn(snippet, text)
        edited = text.replace(snippet, snippet.replace('"Нет марки"', '"Не указана"'))
        text_path.write_text(edited, "utf-8")
        self.assertFalse(md77.build(self.md, draft, updated)["platform_checked"])
        before, after = streams_of(data), streams_of(updated.read_bytes())
        self.assertEqual(before.keys(), after.keys())
        name = DOCUMENT.rsplit("/", 1)[0] + "/" + ert.MODULE_STREAM
        self.assertEqual({n for n in before if before[n] != after[n]}, {name})
        self.assertEqual(ert.decompress_module(after[name]), ert.decompress_module(before[name]).replace(
            '"Нет марки"'.encode("cp1251"), '"Не указана"'.encode("cp1251")))
        second = context77.lookup(updated.read_bytes(), LABEL)
        self.assertEqual(first["matches"], second["matches"])
        self.assertEqual(first["fields"], second["fields"])
        self.assertNotEqual(first["version"], second["version"])
