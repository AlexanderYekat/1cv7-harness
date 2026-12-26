"""A small DBF configuration without any proprietary modules, forms or data."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import ert_module as ert, form77, md77, metadata77, schema77
from test_md77 import md_bytes, streams_of
from test_md77_forms import DOCUMENT, ELEMENT, DIALOG, with_table

SPEC = Path(__file__).resolve().parents[1] / "examples/tis-marking/schema77.json"
DOC_MODULE = "Документ/ЧекККМ/Форма.1s"
HANDLERS = """Функция ПолучитьСтатусПроверкиМарки()
    Возврат ?(ПустаяСтрока(МаркаBase64) = 1, "Нет марки", "Введена");
КонецФункции
Процедура ПредложитьСканирование()
КонецПроцедуры
"""


def fixture(first="500", version="10011", mark="241", duplicate=False):
    tree = [["MainDataContDef", first, version, "7120"],
            ["TaskItem", ["1", "Торговля+Склад, редакция 9.2", "7.70.970"]],
            ["SbCnts", ["133", "Номенклатура", "", "", "0", ["Params"]]],
            ["Documents", ["238", "ЧекККМ", "", "", ["Table Fields",
                ["240", "Количество", "", "", "N", "12", "3", "0"],
                ["241", "МаркаBase64", "", "", "S", "191", "0", "0"]]]],
            ["EnumList"], ["CRC", "1234"]]
    if duplicate:
        tree[4].append(["241", "Старое", "", "", ["EnumVal"]])
    dialog = ert.parse_dialog(with_table(DIALOG))
    browser = schema77.section(dialog, "Browser")
    browser[1] = "1"
    browser[-1] = ["Fixed", ["1", "Количество", "75", "1CEDIT", "4152", "", "Сумма()", "Количество",
                             "240", "1", "10", "0"] + ["0"] * 10,
                   ["1", "Марка", "75", "1CEDIT", "4153", "", "", "МаркаBase64", mark, "1", "10", "0"] + ["0"] * 10]
    return md_bytes(schema77.stream_text(tree),
                    {DOCUMENT.rsplit("/", 1)[0]: "// чек\r\n", ELEMENT.rsplit("/", 1)[0]: "// карточка\r\n"},
                    {DOCUMENT: ert.encode_dialog(form77.serialize_dialog(dialog)), ELEMENT: ert.encode_dialog(DIALOG)})


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "modules"
        self.src = self.folder.parent / "1Cv7.MD"
        self.dst = self.folder.parent / "new.MD"
        self.src.write_bytes(fixture())
        self.spec = json.loads(SPEC.read_text("utf-8"))
        self.save()
        path = self.folder / DOC_MODULE
        path.parent.mkdir(parents=True)
        path.write_text(HANDLERS, "utf-8")

    def save(self):
        self.folder.mkdir(exist_ok=True)
        self.spec["template_sha256"] = metadata77.load(self.src).sha256
        (self.folder / schema77.PROJECT).write_text(json.dumps(self.spec), "utf-8")

    def test_readback_and_no_second_application(self):
        original = self.src.read_bytes()
        dry = md77.build(self.src, self.folder, None)
        self.assertFalse(dry["output"]["published"])
        built = md77.build(self.src, self.folder, self.dst)
        self.assertEqual(dry["output"]["sha256"], built["output"]["sha256"])
        self.assertFalse(built["platform_checked"])
        plan = built["plan"]
        self.assertEqual(plan["attribute"]["id"], 507)
        self.assertEqual(plan["attribute"]["type_id"], 500)
        self.assertTrue(plan["requires_reorganization"])
        new = metadata77.load(self.dst)
        schema77.verify(new, plan)
        self.assertEqual(new._section("MainDataContDef")[1:], ["508", "10009", "7120"])
        self.assertIsNone(new._section("CRC"))
        self.assertEqual(self.src.read_bytes(), original)
        before, after = streams_of(original), streams_of(self.dst.read_bytes())
        self.assertEqual({k for k in before if before[k] != after[k]},
                         {DOCUMENT, DOCUMENT.rsplit("/", 1)[0] + "/MD Programm text", "Metadata/Main MetaData Stream"})

        def fixed(payload):
            dialog = ert.parse_dialog(ert.decode_dialog(payload))
            return schema77.section(schema77.section(dialog, "Browser"), "Fixed")

        cols = fixed(after[DOCUMENT])
        self.assertEqual(cols[2][1], "Статус КМ")
        self.assertEqual(cols[2][6], "ПолучитьСтатусПроверкиМарки()")
        self.assertEqual(cols[1][6], "Сумма();ПредложитьСканирование()")
        self.assertEqual(cols[3], fixed(before[DOCUMENT])[2])
        self.src.write_bytes(self.dst.read_bytes())
        with self.assertRaisesRegex(ert.ErtError, "SHA-256"):
            md77.build(self.src, self.folder, None)
        self.save()
        with self.assertRaisesRegex(ert.ErtError, "уже существует"):
            md77.build(self.src, self.folder, None)

    def test_rejected_before_publication(self):
        for kw, msg in ((dict(duplicate=True), "конфликт"), (dict(first="200"), "занят"),
                        (dict(mark="240"), "привязки"), (dict(version="9000"), "MainDataContDef")):
            with self.subTest(kw=kw):
                self.src.write_bytes(fixture(**kw))
                self.save()
                with self.assertRaisesRegex(ert.ErtError, msg):
                    md77.build(self.src, self.folder, self.dst)
                self.assertFalse(self.dst.exists())

    def test_malformed_spec_and_rejected_readback(self):
        spec_path = self.folder / schema77.PROJECT
        spec_path.write_text('{"schema_version":1,"schema_version":1}', "utf-8")
        with self.assertRaisesRegex(ert.ErtError, "повторяется ключ"):
            md77.build(self.src, self.folder, self.dst)
        self.assertFalse(self.dst.exists())
        self.save()
        plan = md77.build(self.src, self.folder, None)["plan"]
        with self.assertRaisesRegex(ert.ErtError, "номер перечисления"):
            schema77.verify(metadata77.load(self.src), plan)

    def test_invalid_references_and_unsupported_run(self):
        with self.assertRaisesRegex(ert.ErtError, "реорганизации"):
            md77.build(self.src, self.folder, self.dst, allow_schema=False)
        orig = self.spec
        for section, key, value in (("browser", "name", "Количество"), ("browser", "after", "Чужое"),
                                    ("browser", "procedure", "НетПроцедуры"), ("attribute", "enum", "Другое"),
                                    ("attribute", "name", "Код"), ("enumeration", "values",
                                    [{"name": "Один", "caption": "Раз"}] * 2)):
            with self.subTest(key=key):
                self.spec = deepcopy(orig)
                self.spec[section][key] = value
                self.save()
                with self.assertRaises(ert.ErtError):
                    md77.build(self.src, self.folder, self.dst)
                self.assertFalse(self.dst.exists())
