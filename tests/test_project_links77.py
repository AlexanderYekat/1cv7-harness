"""Task 130. Project-scoped, content-versioned links over MD, ERT and text."""

from contextlib import redirect_stdout
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness77 import __version__, cli, connect77, ert_module, project_links77, source_index77
from test_lint77 import make_ert
from test_lint77_attributes import ATTRIBUTE_TEXT
from test_lint77_context import make_cfb, md_streams
from test_mcp77 import Client


OWNER = "Документ.Выписка"
BODY = """Процедура Обновить()
 Если Сумма = 0 Тогда
    Сумма = Итог77();
 КонецЕсли;
КонецПроцедуры
Процедура НеПоле(Сумма)
 Сообщить(Сумма);
КонецПроцедуры
"""
EXPORTS = """Функция Итог77() Экспорт
 Возврат 42;
КонецФункции
Процедура Обход77() Экспорт
 Д = СоздатьОбъект("Документ.Выписка");
 Сообщить(Д.Сумма);
КонецПроцедуры
"""
ERT = """Процедура Сформировать(Вид)
 Док = СоздатьОбъект("Документ.Выписка");
 Копия = Док;
 Если Копия.Сумма = 0 Тогда
    Копия.Сумма = Итог77();
 КонецЕсли;
 Копия.Записать();
 ОткрытьФорму("Документ." + Вид);
 // Копия.Сумма = 123;
 Сообщить("Копия.Сумма");
КонецПроцедуры
"""
DRAFT = """Процедура ИзЧерновика()
 Обход77();
КонецПроцедуры
"""


def configuration(body=BODY):
    streams = md_streams(TypedText__ModuleText_Number1=EXPORTS,
                         Document__Document_Number238__WorkBook=body,
                         TypedText__Transact_Number238="Процедура Проводка()\nСумма = 0;\nКонецПроцедуры")
    streams["Metadata/Main MetaData Stream"] = ert_module.encode_dialog(ATTRIBUTE_TEXT)
    return make_cfb(streams)


def project(root, **kwargs):
    md = root / "1Cv7.MD"
    md.write_bytes(configuration())
    ert = root / "Печать.ert"
    ert.write_bytes(make_ert(ERT))
    draft = root / "Отчёт.1s"
    draft.write_bytes(DRAFT.encode("cp1251"))
    (root / "НеРазрешён.ert").write_bytes(b"bad")
    connect77.connect(root, lint=md, sources=[Path(ert.name), Path(draft.name)], sha256="b"*64,
                      url=f"https://example.org/harness77-{__version__}-py3-none-any.whl", **kwargs)
    return md, ert, draft


class ProjectLinksTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.md, self.ert, self.draft = project(self.root)
        self.config = self.root / ".harness77/config.json"

    def read(self, owner=OWNER, **args):
        return project_links77.read_links(self.root, None, dict(owner=owner, **args))

    def test_read_write_alias_export_and_unresolved(self):
        report = self.read(OWNER.upper())
        self.assertEqual(report["status"], "found", report)
        self.assertEqual(report["owner"], OWNER)
        self.assertEqual(report["modules"], {"md": 3, "ert": 1, "draft": 1})
        self.assertFalse(report["platform_checked"])
        self.assertIsNone(report["next_offset"])
        fields = [f for f in report["links"] if f["kind"] == "field"]
        self.assertTrue(all(f["target"] == OWNER + ".Сумма" for f in fields))
        self.assertCountEqual([(f["source"]["routine"], f["source"]["line"], f["access"]) for f in fields], [
            ("Обновить", 2, "read"), ("Обновить", 3, "write"), ("Проводка", 2, "write"),
            ("Сформировать", 4, "read"), ("Сформировать", 5, "write"), ("Обход77", 6, "read")])
        exports = [f for f in report["links"] if f["kind"] == "export"]
        self.assertCountEqual([(f["source"]["file"], f["definition"]["line"]) for f in exports],
                              [(self.ert.name, 1), (self.md.name, 1), (self.draft.name, 4)])
        gap, = report["gaps"]
        self.assertEqual((gap["code"], gap["resolution"], gap["source"]["line"]),
                         ("dynamic_name", "unresolved", 8))
        self.assertNotIn(str(self.root), str(report))
        self.assertNotIn("НеРазрешён", str(report))
        self.assertNotIn("123", str(fields))

    def test_query_and_local_shadow(self):
        self.ert.write_bytes(make_ert("""Процедура Итог77()
КонецПроцедуры
Процедура Отчёт()
 З = СоздатьОбъект("Запрос");
 З.Выполнить("Итого = Документ.Выписка.Сумма;");
 Итог77();
КонецПроцедуры"""))
        report = self.read()
        links = [r for r in report["links"] if r["source"]["file"] == self.ert.name]
        self.assertEqual([row["target"] for row in links if row["kind"] == "query"], [OWNER + ".Сумма"])
        self.assertIn("local", {r["kind"] for r in links})
        self.assertNotIn("export", {r["kind"] for r in links})
        self.assertFalse(report["gaps"])

    def test_literal_attribute_access_and_computed_names(self):
        self.ert.write_bytes(make_ert("""Процедура Тест(Имя)
 Д = СоздатьОбъект("Документ.Выписка");
 А = Д.ПолучитьАтрибут("сумма");
 Д.УстановитьАтрибут("Сумма", А);
 Д.ПолучитьАтрибут(Имя);
 Б = СоздатьОбъект("Документ." + Имя);
КонецПроцедуры"""))
        report = self.read()
        fields = [r for r in report["links"] if r["source"]["file"] == self.ert.name and r["kind"] == "field"]
        self.assertEqual([(r["source"]["line"], r["access"]) for r in fields], [(3, "read"), (4, "write")])
        self.assertEqual([(r["code"], r["source"]["line"]) for r in report["gaps"]],
                         [("dynamic_name", 5), ("dynamic_name", 6)])

    def test_reuse_only_derived_facts_and_invalidate_even_same_size(self):
        before = self.read()
        self.assertTrue(all(not entry.text for entry in project_links77._last_graph.routines))
        original = self.read()
        before["links"][0]["target"] = "overwritten"
        with patch.object(source_index77.Index, "build", side_effect=AssertionError("reparsed")):
            self.assertEqual(self.read(), original)
        self.draft.write_bytes(self.draft.read_bytes().replace(b"77", b"78"))
        self.assertEqual(self.read(version=original["version"])["code"], "input_changed")
        self.assertNotEqual(self.read()["links"], original["links"])

    def test_connect_refuses_unlisted_types_and_parent_before_activation(self):
        root = self.root / "nested"
        root.mkdir()
        (root / self.md.name).write_bytes(self.md.read_bytes())
        for name in ("../Печать.ert", "output.json", "missing.bsl"):
            with self.assertRaises(ValueError):
                connect77.connect(root, lint=self.md.name, sources=[name], sha256="a"*64,
                                  url=f"https://example.org/harness77-{__version__}-py3-none-any.whl")
            self.assertFalse((root / ".harness77").exists())
            self.assertFalse((root / "harness77.txt").exists())

    def test_live_stdio_rebuilds_and_rechecks_permission(self):
        client = Client(self.root)
        self.addCleanup(client.close)

        def call(**kw):
            response = client.call("project-links", dict(owner=OWNER, **kw))
            value = response["structuredContent"]
            self.assertEqual(value, json.loads(response["content"][0]["text"]))
            self.assertEqual(response["isError"], bool(value["code"]))
            return value

        current = call()
        self.assertEqual(current, self.read())
        self.assertEqual(current["md_version"], sha256(self.md.read_bytes()).hexdigest())
        for path, new in ((self.ert, make_ert("Сообщить(1);")), (self.draft, b"// draft"),
                          (self.md, configuration(BODY.replace("Итог77()", "10")))):
            path.write_bytes(new)
            self.assertEqual(call(version=current["version"])["code"], "input_changed")
            changed = call()
            self.assertEqual(changed["status"], "found")
            self.assertNotEqual(changed["version"], current["version"])
            self.assertNotEqual(changed["links"], current["links"])
            current = changed
        self.assertEqual(call(md_version="f"*64)["code"], "input_changed")
        self.assertEqual(call(path="other")["code"], "invalid_arguments")
        (self.root / "harness77.txt").unlink()
        self.assertEqual(call()["code"], "disabled")

    def test_cli_pagination_and_errors(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(["project-links", OWNER, "--project", str(self.root)]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report, self.read())
        page, combined = {"next_offset": 0}, {"links": [], "gaps": []}
        while page["next_offset"] is not None:
            page = self.read(version=report["version"], offset=page["next_offset"], limit=1024)
            self.assertIsNone(page["code"])
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 1024)
            for k in combined:
                combined[k].extend(page[k])
        for k in combined:
            self.assertEqual(combined[k], report[k])
        self.assertEqual(self.read("Документ.Нет")["status"], "no_match")
        self.assertEqual(self.read(offset=1)["code"], "version_required")
        self.assertEqual(self.read(offset=True)["code"], "invalid_arguments")
        self.assertEqual(self.read(version=report["version"], offset=999)["code"], "invalid_offset")
        self.assertEqual(self.read(owner="../../secret")["code"], "invalid_arguments")

    def test_malformed_and_unbound_inputs(self):
        data = json.loads(self.config.read_text("utf-8"))
        for names in (["../outside.ert"], ["C:/test.ert"], ["a.txt"], [None], "source.ert", ["a.ert", "A.ert"]):
            self.config.write_text(json.dumps(dict(data, sources=names)), "utf-8")
            self.assertIn(self.read()["code"], ("unsafe_path", "sources_invalid"))
        self.config.write_text(json.dumps(data), "utf-8")
        self.ert.write_bytes(b"invalid")
        self.assertEqual(self.read()["code"], "invalid_source")
        self.ert.unlink()
        self.assertEqual(self.read()["code"], "source_missing")
        self.config.write_text(json.dumps(dict(data, sources=[])), "utf-8")
        self.md.write_bytes(b"invalid")
        self.assertEqual(self.read()["code"], "invalid_md")
