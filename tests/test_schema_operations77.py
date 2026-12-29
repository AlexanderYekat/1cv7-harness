"""File-only schema77 projects. All inputs are miniature synthetic MD containers."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from harness77 import ert_module as ert, form77, lint77, md77, metadata77, schema77
from harness77.form_tabs77 import build_module
from test_lint77_context import contents, profile, worksheet
from test_md77 import md_bytes, streams_of
from test_md77_forms import DIALOG, DOCUMENT, ELEMENT, GROUP
from test_schema77 import DOC_MODULE, HANDLERS, SPEC, fixture

META = "Metadata/Main MetaData Stream"
CHECK_MODULE = DOCUMENT.rsplit("/", 1)[0] + "/" + ert.MODULE_STREAM
CARD_MODULE = ELEMENT.rsplit("/", 1)[0] + "/" + ert.MODULE_STREAM
CARD_FILE = "Справочник/Номенклатура/ФормаЭлемента.1s"
ENUM, ATTR, BROWSER = "enumeration", "attribute", "browser"
ALL = (ENUM, ATTR, BROWSER)
KIND = "ГруппыМаркировки"
TABS = [{"caption": "Товар", "layers": ["Основной"]}]


def tree_with_type():
    tree = metadata77.Metadata(fixture())._tree
    schema77.section(tree, "EnumList").append(
        ["310", KIND, "", "Группы", ["EnumVal", ["311", "Масла", "", "Масла", "Масла"]]])
    return tree


def sample(tree, *, module="// чек\r\n", dialog=None, global_module=None):
    modules = {} if module is None else {DOCUMENT.rsplit("/", 1)[0]: module}
    if global_module is not None:
        modules[md77.GLOBAL.rsplit("/", 1)[0]] = global_module
    payload = streams_of(fixture())[DOCUMENT] if dialog is None else ert.encode_dialog(dialog)
    return md_bytes(schema77.stream_text(tree), modules, {DOCUMENT: payload, ELEMENT: ert.encode_dialog(DIALOG)})


def columns(payload):
    tree = ert.parse_dialog(ert.decode_dialog(payload))
    return schema77.section(schema77.section(tree, "Browser"), "Fixed")[1:]


def with_price_column(binding, *, kind="1CEDIT", data_type=("N", "12", "2", "0"), caption="Цена"):
    tree = tree_with_type()
    doc = schema77.section(tree, "Documents")[1]
    schema77.section(doc, "Table Fields").append(["242", "Цена", "", "", *data_type])
    dialog = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
    fixed = schema77.section(schema77.section(dialog, "Browser"), "Fixed")
    price = fixed[1].copy()
    price[1], price[3], price[4], price[6:9] = caption, kind, "4151", ["", "Цена", binding]
    fixed.append(price)
    return sample(tree, module=HANDLERS, dialog=form77.serialize_dialog(dialog))


def with_formula(formula, *, module=HANDLERS, column=1, global_module=None):
    tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
    schema77.section(schema77.section(tree, "Browser"), "Fixed")[column][6] = formula
    return sample(tree_with_type(), module=module, dialog=form77.serialize_dialog(tree), global_module=global_module)


def with_computed_column(formula, *, module=HANDLERS, global_module=None):
    tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
    fixed = schema77.section(schema77.section(tree, "Browser"), "Fixed")
    extra = fixed[1].copy()
    extra[1], extra[3], extra[4], extra[6:9] = "Цена", "STATIC", "4151", [formula, "Цена", "0"]
    fixed.append(extra)
    return sample(tree_with_type(), module=module, dialog=form77.serialize_dialog(tree), global_module=global_module)


def handlers_returning(expression):
    lines = HANDLERS.splitlines(keepends=True)
    lines[1] = f"    Возврат {expression};\n"
    return "".join(lines)


def with_control_name(data, identifier):
    streams = streams_of(data)
    dialog = ert.parse_dialog(ert.decode_dialog(streams[DOCUMENT]))
    field = next(c for c in schema77.section(dialog, "Controls")[1:] if c[form77.ID] == "4154")
    field[form77.IDENTIFIER] = identifier
    streams[DOCUMENT] = ert.encode_dialog(form77.serialize_dialog(dialog))
    return md_bytes(modules={}, extra=streams)


def with_worksheet(*areas, selected="Page.1", stream=DOCUMENT, dialog=None, listing=None):
    folder = stream.rsplit("/", 1)[0]
    return md_bytes(schema77.stream_text(tree_with_type()), {folder: HANDLERS}, {
        stream: streams_of(fixture())[stream] if dialog is None else ert.encode_dialog(dialog),
        f"{folder}/Container.Contents": contents("Page.1", "Page.2") if listing is None else listing,
        f"{folder}/Container.Profile": profile(selected) if selected is not None else b"",
        f"{folder}/Page.1": worksheet(*areas),
        f"{folder}/Page.2": worksheet("Итог"),
    })


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class SchemaOperationsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src, self.dst = self.root / "in.MD", self.root / "out.MD"
        self.folder = self.root / "modules"
        self.full = json.loads(SPEC.read_text("utf-8"))

    def project(self, data, *operations, handlers=None):
        self.src.write_bytes(data)
        self.folder.mkdir(exist_ok=True)
        spec = {"schema_version": 1, "template_sha256": sha256(data).hexdigest()}
        spec.update({key: deepcopy(self.full[key]) for key in operations})
        self.save(spec)
        if handlers is not None:
            path = self.folder / DOC_MODULE
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(handlers, "utf-8")
        return spec

    def save(self, spec):
        raw = spec if isinstance(spec, bytes) else json.dumps(spec).encode()
        (self.folder / schema77.PROJECT).write_bytes(raw)

    def rejected(self, message, **kwargs):
        before = snapshot(self.root)
        with patch.object(md77, "_publish") as publish:
            for output in (None, self.dst):
                with self.assertRaisesRegex(ert.ErtError, message):
                    md77.build(self.src, self.folder, output, **kwargs)
                publish.assert_not_called()
                self.assertFalse(self.dst.exists())
                self.assertEqual(snapshot(self.root), before)

    def build_checked(self, expected, *, formula_after="Сумма();ПредложитьСканирование()"):
        inputs = snapshot(self.root)
        data = self.src.read_bytes()
        with patch.object(md77, "_publish") as publish:
            dry = md77.build(self.src, self.folder, None)
            publish.assert_not_called()
        self.assertEqual(snapshot(self.root), inputs)
        self.assertIs(dry["output"]["published"], False)
        self.assertIs(dry["verification"]["disk_readback"], False)
        built = md77.build(self.src, self.folder, self.dst)
        result = self.dst.read_bytes()
        self.assertEqual(snapshot(self.root), inputs | {self.dst.relative_to(self.root): result})
        self.assertEqual((dry["operation"], built["operation"]), ("md-plan", "md-build"))
        self.assertEqual(dry["plan"], built["plan"])
        self.assertEqual(dry["changed_forms"], built["changed_forms"])
        self.assertEqual(dry["changed"], built["changed"])
        for report in (dry, built):
            self.assertIs(report["platform_checked"], False)
            self.assertEqual(report["plan"]["template_sha256"], sha256(data).hexdigest())
            self.assertEqual(report["output"]["sha256"], sha256(result).hexdigest())
            self.assertEqual(report["output"]["size_bytes"], len(result))
        for key in ("disk_readback", "inputs_unchanged", "other_streams", "directory_metadata", "metadata_stream"):
            self.assertIs(built["verification"][key], True)
        reported = {item["path"] for item in built["changed"] + built["changed_forms"]}
        self.assertEqual(reported, expected - {META})
        before, after = streams_of(data), streams_of(result)
        self.assertEqual(before.keys(), after.keys())
        self.assertEqual({k for k in before if before[k] != after[k]}, expected)
        old, new = ert.CompoundFile(data), ert.CompoundFile(result)
        for a, b in zip(old.directory_entries, new.directory_entries, strict=True):
            # Only sector addresses and sizes of streams and the root may be repacked.
            end = 116 if a.object_type in (2, 5) else 128
            self.assertEqual(a.raw[:end], b.raw[:end], a.name)
        metadata = metadata77.load(self.dst)
        schema77.verify(metadata, built["plan"])
        for change in built["changed_forms"]:
            text = ert.decode_dialog(after[change["path"]])
            self.assertEqual(change["kinds"], form77.kinds(text, metadata, metadata))
        if DOCUMENT in expected:
            self.check_columns(built["plan"][BROWSER], before[DOCUMENT], after[DOCUMENT], formula_after)
        return built["plan"], metadata

    def check_columns(self, col, original, result, formula_after):
        before, after = columns(original), columns(result)
        requested = json.loads((self.folder / schema77.PROJECT).read_bytes())[BROWSER]
        number = max(int(row[4]) for row in before) + 1
        self.assertEqual((col["document_id"], col["after_field_id"], col["preserve_field_id"]), (238, 240, 241))
        self.assertEqual((col["id"], col["type"]), (number, "computed string"))
        self.assertEqual((col["formula_before"], col["formula_after"]), (before[0][6], formula_after))
        self.assertEqual(col["formula"], requested["function"] + "()")
        self.assertEqual(after[1][1:9], [requested["caption"], "72", "STATIC", str(number), "",
                                        col["formula"], requested["name"], "0"])
        before[0][6] = col["formula_after"]
        self.assertEqual(after[:1] + after[2:], before)
        self.assertIn(["МаркаBase64", "241"], [row[7:9] for row in after])

    def check_selection(self, *operations):
        existing = ATTR in operations and ENUM not in operations
        data = sample(tree_with_type()) if existing else fixture()
        self.project(data, *operations, handlers=HANDLERS if BROWSER in operations else None)
        storage = ENUM in operations or ATTR in operations
        expected = {META} if storage else set()
        if BROWSER in operations:
            expected.update((DOCUMENT, CHECK_MODULE))
        plan, new = self.build_checked(expected)
        self.assertEqual(set(ALL).intersection(plan), set(operations))
        if BROWSER in operations:
            self.assertEqual(plan[BROWSER]["name"], "СтатусМарки")
        self.assertIs(plan["requires_reorganization"], storage)
        self.assertEqual(plan["source_format"], "10011")
        self.assertEqual(plan["transport_format"], "10009" if storage else "10011")
        original = metadata77.Metadata(data)
        number = 500
        if ENUM in operations:
            self.assertEqual(plan[ENUM]["id"], number)
            self.assertEqual(new.number("E", KIND), number)
            self.assertEqual(plan[ENUM]["values"], [dict(v, id=i) for i, v in enumerate(self.full[ENUM]["values"], 501)])
            number += 7
        else:
            self.assertEqual(new._section("EnumList"), original._section("EnumList"))
        if ATTR in operations:
            item = plan[ATTR]
            type_id = 310 if existing else 500
            self.assertEqual((item["catalog_id"], item["id"], item["type_id"]), (133, number, type_id))
            self.assertEqual(item["type_source"], "template" if existing else ENUM)
            self.assertEqual(item["type"], "Перечисление." + KIND)
            self.assertEqual((item["use"], item["periodic"], item["backfill"]), ("element", False, False))
            field = new.attributes("Справочник", "Номенклатура")["группамаркировки"]
            self.assertEqual((field.code, field.kind, field.number, field.use), ("E", KIND, type_id, ("element",)))
            number += 1
        else:
            self.assertEqual(new._section("SbCnts"), original._section("SbCnts"))
        self.assertEqual(new._section("Documents"), original._section("Documents"))
        self.assertEqual(schema77.identifiers(new._tree), schema77.identifiers(original._tree) | set(range(500, number)))
        self.assertEqual(new._section("MainDataContDef")[1:], [str(number), plan["transport_format"], "7120"])
        self.assertEqual(new._section("CRC"), None if storage else ["CRC", "1234"])
        return plan

    def test_enumeration(self):
        self.check_selection(ENUM)

    def test_attribute(self):
        self.check_selection(ATTR)

    def test_browser(self):
        self.check_selection(BROWSER)

    def test_enumeration_attribute(self):
        self.check_selection(ENUM, ATTR)

    def test_enumeration_browser(self):
        self.check_selection(ENUM, BROWSER)

    def test_attribute_browser(self):
        self.check_selection(ATTR, BROWSER)

    def test_full_project_in_both_orders(self):
        plan = self.check_selection(*ALL)
        original = self.dst.read_bytes()
        self.dst = self.root / "reversed.MD"
        self.assertEqual(self.check_selection(*reversed(ALL)), plan)
        self.assertEqual(self.dst.read_bytes(), original)

    def test_no_catalog_document_or_modules_for_enumeration_in_10009(self):
        tree = [["MainDataContDef", "80", "10009", "7120"], ["EnumList"]]
        spec = self.project(md_bytes(schema77.stream_text(tree), modules={}), ENUM)
        spec[ENUM]["values"] = [{"name": "Масла", "caption": "Масла"}]
        self.save(spec)
        plan, new = self.build_checked({META})
        self.assertEqual((plan["source_format"], plan["transport_format"]), ("10009", "10009"))
        self.assertEqual(new._section("MainDataContDef")[1], "82")
        self.assertEqual(new._section("EnumList")[1][4][1][:2], ["81", "Масла"])

    def test_attribute_bound_to_a_previous_enumeration_build(self):
        spec = self.project(fixture(), ENUM)
        spec[ENUM]["values"] = [{"name": "Масла", "caption": "Масла"}]
        self.save(spec)
        _, first = self.build_checked({META})
        self.assertEqual(first._section("MainDataContDef")[1:], ["502", "10009", "7120"])
        data = self.dst.read_bytes()
        self.dst = self.root / "second.MD"
        self.project(data, ATTR)
        plan, second = self.build_checked({META})
        self.assertEqual(plan["template_sha256"], first.sha256)
        item = plan[ATTR]
        self.assertEqual((item["type_source"], item["type_id"], item["id"]), ("template", 500, 502))
        self.assertEqual(second._section("EnumList"), first._section("EnumList"))
        self.assertEqual(second._section("MainDataContDef")[1:], ["503", "10009", "7120"])

    def test_existing_type_even_when_creating_another(self):
        tree = tree_with_type()
        tree.remove(schema77.section(tree, "Documents"))
        spec = self.project(sample(tree, module=None, dialog=DIALOG), ATTR, ENUM)
        spec[ENUM]["name"] = "ДругиеГруппы"
        spec[ATTR]["enum"] = KIND.lower()
        self.save(spec)
        plan, new = self.build_checked({META})
        self.assertEqual((plan[ATTR]["type"], plan[ATTR]["type_source"]), ("Перечисление." + KIND, "template"))
        self.assertEqual(new.number("E", "ДругиеГруппы"), 500)
        self.assertEqual(new.attributes("Справочник", "Номенклатура")["группамаркировки"].number, 310)
        for key, wrong in (("type", "Перечисление.ДругиеГруппы"), ("type_id", 500), ("type_source", ENUM)):
            with self.subTest(key=key), self.assertRaisesRegex(ert.ErtError, "тип"):
                schema77.verify(new, plan | {ATTR: plan[ATTR] | {key: wrong}})

    def test_browser_without_catalog_enum_or_module_edit(self):
        tree = metadata77.Metadata(fixture())._tree
        tree = [row for row in tree if row[0] not in ("SbCnts", "EnumList")]
        module = HANDLERS.replace("ПредложитьСканирование()", "ПредложитьСканирование(Режим = 0)")
        self.project(sample(tree, module=module), BROWSER)
        plan, new = self.build_checked({DOCUMENT})
        self.assertIs(plan["requires_reorganization"], False)
        self.assertEqual(new._tree, tree)

    def prepare_demo(self):
        work = self.root / "demo"
        process = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SPEC.with_name("prepare.py")),
                                  "--demo", "--output", str(work)], capture_output=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr.decode("utf-8"))
        self.src, self.folder = work / "demo.MD", work / "modules"
        return json.loads(process.stdout)

    def test_demo_116(self):
        dry = self.prepare_demo()
        self.assertEqual(self.src.read_bytes(), fixture())
        plan, new = self.build_checked({META, DOCUMENT, CHECK_MODULE, ELEMENT, CARD_MODULE})
        self.assertEqual(dry["plan"], plan)
        self.assertEqual(dry["output"]["sha256"], new.sha256)
        self.assertIs(dry["output"]["published"], False)
        self.assertIs(dry["platform_checked"], False)
        self.assertEqual(dry["modules"]["index"]["md_sha256"], plan["template_sha256"])
        self.assertEqual((plan[ENUM]["id"], plan[ATTR]["id"]), (500, 507))
        self.assertEqual(new._section("MainDataContDef")[1:], ["508", "10009", "7120"])
        self.assertIsNone(new._section("CRC"))
        values = self.full[ENUM]["values"]
        self.assertEqual(len(values), 6)
        self.assertEqual(list(new.enum_values(KIND).values()), [v["name"] for v in values])
        params = schema77.section(new._section("SbCnts")[1], "Params")
        self.assertEqual(params[1], ["507", "ГруппаМаркировки", "", "Группа маркировки", "E", "0", "0", "500",
                                     "0", "0", "0", "1", "0", "0", "1", "0", "0"])
        streams = streams_of(self.dst.read_bytes())
        card = form77.describe(ert.decode_dialog(streams[ELEMENT]), new)
        self.assertEqual([(c["class"], c["formula"]) for c in card["controls"][-2:]],
                         [("COMBOBOX", "ВыбранаГруппа()"), ("BUTTON", "СброситьГруппу()")])
        code = ert.decompress_module(streams[CARD_MODULE]).decode("cp1251")
        self.assertIn("Не маркируется", code)
        for value in values:
            self.assertIn(f'Перечисление.{KIND}.{value["name"]}, "{value["caption"]}"', code)
        self.assertEqual(ert.decompress_module(streams[CHECK_MODULE]).decode("cp1251"), ert.normalize_newlines(HANDLERS))

    def test_invalid_json_keys_versions_and_encoding(self):
        spec = self.project(fixture())
        enum = self.full[ENUM]
        cases = [
            (spec, "хотя бы одна операция"),
            (spec | {"unknown": {}}, "unknown"),
            (spec | {"schema_version": True}, "версия"),
            (spec | {"schema_version": 2}, "версия"),
            (spec | {"template_sha256": "0" * 64, ENUM: enum}, "SHA-256"),
            (spec | {ENUM: None}, "объект"),
            (spec | {ENUM: enum | {"unexpected": 1}}, "unexpected"),
            (spec | {ENUM: enum | {"values": []}}, "значения"),
            (spec | {ENUM: enum | {"values": enum["values"] * 43}}, "значения"),
            (spec | {ENUM: enum | {"values": [{"name": "Тест"}]}}, "caption"),
            (spec | {ATTR: {"catalog": "Номенклатура"}}, "enum"),
            (spec | {BROWSER: {"document": "ЧекККМ"}}, "preserve"),
            (spec | {ENUM: enum | {"name": "Если"}}, "недопустимое имя"),
            (spec | {ENUM: enum | {"name": "1-ое"}}, "недопустимое имя"),
            (spec | {ENUM: enum | {"caption": "Тест\n"}}, "строка"),
            (spec | {ENUM: enum | {"caption": "❄"}}, "Windows-1251"),
            (b'{"browser": {}, "browser": {}}', "повторяется ключ browser"),
            (b'{"enumeration":{"name":"A","name":"B"}}', "повторяется ключ name"),
            (b'\xff', "UTF-8"), (b'{', "JSON")]
        for bad, message in cases:
            with self.subTest(bad=bad):
                self.save(bad)
                self.rejected(message)

    def test_duplicate_values_and_conflicts(self):
        spec = self.project(fixture(), ENUM)
        for key in ("name", "caption"):
            bad = deepcopy(spec)
            values = bad[ENUM]["values"]
            values[1][key] = values[0][key].lower()
            self.save(bad)
            self.rejected("повтор значения")
        self.project(sample(tree_with_type()), ENUM)
        self.rejected("перечисление уже существует")
        tree = tree_with_type()
        schema77.section(tree, "EnumList").append(["320", KIND.lower(), "", "", ["EnumVal"]])
        self.project(sample(tree), ATTR)
        self.rejected("повторяется")

    def test_existing_enumeration_must_have_readable_values(self):
        for duplicate_section in (False, True):
            with self.subTest(duplicate_section=duplicate_section):
                tree = tree_with_type()
                enum = schema77.section(tree, "EnumList")[1]
                if duplicate_section:
                    enum.append(["EnumVal"])
                else:
                    schema77.section(enum, "EnumVal").append(["312", "масла", "", "", ""])
                self.project(sample(tree), ATTR)
                self.rejected("повторяется")

    def test_verify_rechecks_values_of_the_referenced_type(self):
        self.project(sample(tree_with_type()), ATTR)
        plan, new = self.build_checked({META})
        tree = new._tree
        schema77.section(tree, "EnumList")[1].append(["EnumVal"])
        with self.assertRaisesRegex(ert.ErtError, "повторяется список значений"):
            schema77.verify(metadata77.Metadata(sample(tree)), plan)

    def test_new_enumeration_cannot_resolve_an_unrelated_reference(self):
        for part in ("Params", "Head Fields", "Table Fields", "GenJrnlFldDef", "Props", "Consts"):
            with self.subTest(part=part):
                tree = metadata77.Metadata(fixture())._tree
                row = ["344", "ПрежнийВид", "", "", "E", "0", "0", "500"] + ["0"] * 9
                if part == "Params":
                    schema77.section(schema77.section(tree, "SbCnts")[1], part).append(row)
                elif part == "Head Fields":
                    schema77.section(tree, "Documents")[1].append([part, row])
                elif part == "Table Fields":
                    schema77.section(schema77.section(tree, "Documents")[1], part).append(row)
                elif part == "Props":
                    tree.insert(-1, ["Registers", ["343", "Остатки", "", "", [part, row]]])
                else:
                    tree.insert(-1, [part, row])
                self.project(sample(tree), ENUM)
                self.rejected("ПрежнийВид.*500")

    def test_attribute_conflicts_with_unchanged_catalog_controls(self):
        for path, kind, code, number in ((ELEMENT, "BMASKED", "U", "0"), (ELEMENT, "1CEDIT", "E", "320"),
                                         (ELEMENT, "BUTTON", "E", "310"), (GROUP, "1CEDIT", "E", "310")):
            with self.subTest(path=path, kind=kind, code=code, number=number):
                dialog = ert.parse_dialog(DIALOG)
                control = schema77.section(dialog, "Controls")[3]
                control[form77.CLASS], control[form77.TYPE], control[form77.OBJECT] = kind, code, number
                data = md_bytes(schema77.stream_text(tree_with_type()), modules={},
                                extra={path: ert.encode_dialog(form77.serialize_dialog(dialog))})
                spec = self.project(data, ATTR)
                spec[ATTR]["name"] = "ВыбДатаНач"
                self.save(spec)
                self.rejected("Форма.*ВыбДатаНач")

    def test_attribute_conflicts_with_edited_demo_card_module(self):
        self.prepare_demo()
        card = self.folder / CARD_FILE
        original = card.read_text("utf-8")
        for prefix in ("Перем группаМаркировки;\n",
                       "Процедура ВыгрузкаЭ02() Далее;\nПерем Иное, ГРУППАМАРКИРОВКИ Экспорт;\n"):
            with self.subTest(prefix=prefix):
                card.write_text(prefix + original, "utf-8")
                self.rejected("имя реквизита ГруппаМаркировки.*модул")

    def test_attribute_checks_final_card_module_even_without_form_description(self):
        for code in ("Функция группаМаркировки()\nВозврат 1;\nКонецФункции",
                     "Процедура ГруппаМаркировки()\nКонецПроцедуры", "Перем ГруппаМаркировки;"):
            with self.subTest(code=code):
                data = md_bytes(schema77.stream_text(tree_with_type()), {ELEMENT.rsplit("/", 1)[0]: code},
                                {ELEMENT: ert.encode_dialog(DIALOG)})
                spec = self.project(data, ATTR)
                spec[ATTR]["catalog"] = "номенклатура"
                self.save(spec)
                self.rejected("имя реквизита ГруппаМаркировки.*модул")
        # Replacing the conflicting module frees the name. Reads and assignments are legitimate.
        card = self.folder / CARD_FILE
        card.parent.mkdir(parents=True)
        card.write_text("// Перем ГруппаМаркировки;\nПроцедура Выбрать(Вид)\n"
                        "    ГруппаМаркировки = Вид;\nКонецПроцедуры", "utf-8")
        plan, _ = self.build_checked({META, CARD_MODULE})
        self.assertEqual(plan[ATTR]["type_id"], 310)

    def add_tabs(self, path, stream):
        data = self.src.read_bytes()
        desc = form77.describe(ert.decode_dialog(streams_of(data)[stream]), metadata77.Metadata(data))
        desc["form"]["tabs"] = TABS
        target = (self.folder / path).with_suffix(".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(form77.dumps(desc), "utf-8")

    def test_attribute_conflicts_with_handler_generated_by_form_tabs(self):
        spec = self.project(fixture(), ENUM, ATTR)
        spec[ATTR]["name"] = "ПриВыбореЗакладки"
        self.save(spec)
        self.add_tabs(CARD_FILE, ELEMENT)
        self.rejected("имя реквизита ПриВыбореЗакладки.*модул")

    def test_attribute_variable_after_forward_and_generated_tabs(self):
        code = ("Процедура Заполнить() Далее;\nПерем ГруппаМаркировки;\n"
                "Процедура Заполнить()\nКонецПроцедуры\n")
        data = md_bytes(schema77.stream_text(tree_with_type()), {ELEMENT.rsplit("/", 1)[0]: code},
                        {ELEMENT: ert.encode_dialog(DIALOG)})
        self.project(data, ATTR)
        self.add_tabs(CARD_FILE, ELEMENT)
        self.rejected("имя реквизита ГруппаМаркировки.*модул")

    def test_column_variable_after_forward_and_generated_tabs(self):
        code = "Процедура ПредложитьСканирование() Далее;\nПерем СтатусМарки;\n" + HANDLERS
        self.project(fixture(), BROWSER, handlers=code)
        self.add_tabs(DOC_MODULE, DOCUMENT)
        self.rejected("имя колонки СтатусМарки.*модул")
        # A local declaration in a handler after the new tab events is still local.
        local = HANDLERS.replace("КонецПроцедуры", "Перем СтатусМарки;\nКонецПроцедуры")
        self.project(fixture(), BROWSER, handlers=local)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_regenerated_tabs_restore_original_module_bytes(self):
        original = build_module(ert.normalize_newlines(HANDLERS), TABS)
        self.project(sample(tree_with_type(), module=original), BROWSER, handlers=HANDLERS)
        self.add_tabs(DOC_MODULE, DOCUMENT)
        self.build_checked({DOCUMENT})

    def test_new_enumeration_cannot_change_a_preexisting_form_reference(self):
        tree = metadata77.Metadata(fixture())._tree
        dialog = ert.parse_dialog(DIALOG)
        field = schema77.section(dialog, "Controls")[3]
        field[form77.TYPE], field[form77.OBJECT] = "E", "500"
        data = md_bytes(schema77.stream_text(tree), modules={},
                        extra={ELEMENT: ert.encode_dialog(form77.serialize_dialog(dialog))})
        self.project(data, ENUM)
        self.rejected("ФормаЭлемента.*4154.*500")

    def test_old_control_cannot_acquire_future_kind_even_with_invalid_dimensions(self):
        for length, precision in (("0", "0"), ("1", "0"), ("0", "1")):
            dialog = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
            field = schema77.section(dialog, "Controls")[3]
            field[form77.TYPE:form77.OBJECT + 1] = ["E", length, precision, "500"]
            data = sample(metadata77.Metadata(fixture())._tree, module=HANDLERS, dialog=form77.serialize_dialog(dialog))
            for operations in ((ENUM,), (BROWSER,), (BROWSER, ENUM)):
                with self.subTest(operations=operations, length=length, precision=precision):
                    self.project(data, *operations)
                    self.rejected("4154.*500")

    def test_browser_rejects_malformed_references_even_to_existing_kinds(self):
        for code, number in (("E", "310"), ("B", "133"), ("O", "0")):
            for length, precision in (("1", "0"), ("0", "1")):
                with self.subTest(code=code, length=length, precision=precision):
                    dialog = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
                    field = schema77.section(dialog, "Controls")[3]
                    field[form77.TYPE:form77.OBJECT + 1] = [code, length, precision, number]
                    data = sample(tree_with_type(), module=HANDLERS, dialog=form77.serialize_dialog(dialog))
                    self.project(data, BROWSER)
                    self.rejected(f"4154.*{code}/{number}.*длина.*точность")

    def test_compatible_element_field_can_bind_to_existing_type(self):
        dialog = ert.parse_dialog(DIALOG)
        control = schema77.section(dialog, "Controls")[3]
        control[form77.TYPE], control[form77.OBJECT] = "E", "310"
        data = md_bytes(schema77.stream_text(tree_with_type()), modules={},
                        extra={ELEMENT: ert.encode_dialog(form77.serialize_dialog(dialog))})
        spec = self.project(data, ATTR)
        spec[ATTR]["name"] = "ВыбДатаНач"
        self.save(spec)
        _, new = self.build_checked({META})
        self.assertEqual(new.attributes("Справочник", "Номенклатура")["выбдатанач"].number, 310)

    def rename_card_field(self, tree, *, text=DIALOG, name="ВыбДатаНач", added=None):
        data = md_bytes(schema77.stream_text(tree), {ELEMENT.rsplit("/", 1)[0]: "// карточка\r\n"},
                        {ELEMENT: ert.encode_dialog(text)})
        spec = self.project(data, ATTR)
        spec[ATTR]["name"] = name
        self.save(spec)
        desc = form77.describe(text, metadata77.Metadata(data))
        desc["controls"][2]["identifier"] = "НачальнаяДата"
        if added:
            desc["controls"].append(added)
        path = (self.folder / CARD_FILE).with_suffix(".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(form77.dumps(desc), "utf-8")
        return desc

    def test_attribute_can_use_name_freed_by_card_edit(self):
        desc = self.rename_card_field(tree_with_type())
        plan, new = self.build_checked({META, ELEMENT})
        self.assertEqual((plan[ATTR]["name"], plan[ATTR]["type_id"]), ("ВыбДатаНач", 310))
        self.assertEqual(new.attributes("Справочник", "Номенклатура")["выбдатанач"].number, 310)
        text = ert.decode_dialog(streams_of(self.dst.read_bytes())[ELEMENT])
        self.assertEqual(form77.describe(text, new)["controls"], desc["controls"])

    def test_card_rename_cannot_change_an_existing_binding_or_take_new_attribute(self):
        tree = tree_with_type()
        field = ["312", "ВыбДатаНач", "", "", "U", "0", "0", "0", "0", "0", "0", "1", "0", "0", "1", "0", "0"]
        schema77.section(schema77.section(tree, "SbCnts")[1], "Params").append(field)
        self.rename_card_field(tree, name="ДругаяГруппа")
        self.rejected("4154.*привязку.*ВыбДатаНач")
        dialog = ert.parse_dialog(DIALOG)
        control = schema77.section(dialog, "Controls")[3]
        control[form77.TYPE], control[form77.OBJECT] = "E", "310"
        self.rename_card_field(tree_with_type(), text=form77.serialize_dialog(dialog), name="НачальнаяДата")
        self.rejected("4154.*привязку.*НачальнаяДата")

    def test_new_attribute_field_can_replace_a_freed_card_identifier(self):
        added = {"class": "BMASKED", "identifier": "выбДатаНач", "x": 12, "y": 16, "width": 100, "height": 13,
                 "type": {"kind": "reference", "object": "Справочник.Номенклатура"}}
        self.rename_card_field(tree_with_type(), added=added)
        self.rejected("4155.*[Вв]ыбДатаНач")
        added["type"]["object"] = "Перечисление." + KIND
        self.rename_card_field(tree_with_type(), added=added)
        _, new = self.build_checked({META, ELEMENT})
        text = ert.decode_dialog(streams_of(self.dst.read_bytes())[ELEMENT])
        self.assertEqual(form77.kinds(text, new, new)[0]["target_object_id"], 310)
        changes = md77.build(self.src, self.folder, None)["changed_forms"][0]["changes"]
        self.assertEqual(changes[-1]["attribute"], "Справочник.Номенклатура.ВыбДатаНач")

    def test_new_controls_in_card_and_check_can_use_new_enumeration(self):
        data = fixture()
        self.src.write_bytes(data)
        md77.extract(self.src, self.folder)
        self.project(data, *reversed(ALL), handlers=HANDLERS)
        for file, identifier in ((CARD_FILE, "ГруппаМаркировки"), (DOC_MODULE, "ВыборГруппы")):
            path = (self.folder / file).with_suffix(".json")
            desc = json.loads(path.read_text("utf-8"))
            desc["controls"].append({"class": "BMASKED", "identifier": identifier,
                                     "x": 15, "y": 125, "width": 50, "height": 13,
                                     "type": {"kind": "reference", "object": "Перечисление." + KIND}})
            path.write_text(form77.dumps(desc), "utf-8")
        plan, new = self.build_checked({META, ELEMENT, DOCUMENT, CHECK_MODULE})
        self.assertEqual(plan[ATTR]["type_id"], 500)
        streams = streams_of(self.dst.read_bytes())
        for stream in (ELEMENT, DOCUMENT):
            field, = form77.kinds(ert.decode_dialog(streams[stream]), new, new)
            self.assertEqual((field["control"], field["code"], field["object_id"], field["target_object_id"]),
                             (4155, "E", 500, 500))

    def test_attribute_checks_table_of_element_form(self):
        spec = self.project(with_worksheet("группаМАРКИРОВКИ", stream=ELEMENT), ATTR)
        for name in ("ГруппаМаркировки", "Таблица", "Table"):
            with self.subTest(name=name):
                self.save(spec | {ATTR: spec[ATTR] | {"name": name}})
                self.rejected(f"имя реквизита {name}.*контекст")
        self.project(with_worksheet("ГруппаМаркировки", stream=ELEMENT, selected="Page.2"), ATTR)
        self.build_checked({META})

    def test_compatible_control_does_not_hide_card_area(self):
        dialog = ert.parse_dialog(DIALOG)
        field = schema77.section(dialog, "Controls")[3]
        field[form77.TYPE], field[form77.OBJECT] = "E", "310"
        text = form77.serialize_dialog(dialog)
        for page in ("Page.1", "Page.2"):
            data = with_worksheet("выбДатаНач", selected=page, stream=ELEMENT, dialog=text)
            spec = self.project(data, ATTR)
            spec[ATTR]["name"] = "ВыбДатаНач"
            self.save(spec)
            if page == "Page.1":
                self.rejected("имя реквизита ВыбДатаНач.*контекст")
            else:
                self.build_checked({META})

    def test_selected_worksheet_must_resolve_to_one_page(self):
        listing = contents("Page.1", "Page.2")
        duplicate = listing.replace(b'"Page.2","Page.2"', b'"Page.2","Page.1"')
        for operation, stream in ((ATTR, ELEMENT), (BROWSER, DOCUMENT)):
            for pages, selected in ((listing, "Page.3"), (duplicate, "Page.1"), (contents(), "Page.1")):
                with self.subTest(operation=operation, pages=pages, selected=selected):
                    data = with_worksheet("Область", stream=stream, selected=selected, listing=pages)
                    self.project(data, operation)
                    self.rejected(r"MoxelName.*Page\.")

    def test_no_selected_worksheet_keeps_table_but_no_areas(self):
        for i, selected in enumerate((None, "", "\x01Blank")):
            with self.subTest(selected=selected):
                self.dst = self.root / f"no-areas{i}.MD"
                spec = self.project(with_worksheet("СтатусМарки", selected=selected), BROWSER)
                self.save(spec | {BROWSER: spec[BROWSER] | {"name": "Table"}})
                self.rejected("имя колонки.*контекст")
                self.save(spec)
                self.build_checked({DOCUMENT})

    def test_worksheet_is_selected_by_escaped_title_not_stream_name(self):
        title = 'Лист ""А""'
        listing = contents("Page.1", "Page.2").replace(b'"Page.1","Page.1"', f'"Page.1","{title}"'.encode("cp1251"))
        data = with_worksheet("СтатусМарки", selected=title, listing=listing)
        self.project(data, BROWSER)
        self.rejected("имя колонки.*контекст")
        self.project(data, ATTR)
        self.build_checked({META})

    def test_bad_layout_crc_and_identifiers(self):
        for data, message in ((fixture(version="9000"), "MainDataContDef"), (fixture(version="10009"), "CRC"),
                              (fixture(first="200"), "занят"), (fixture(first=str(2**31 - 2)), "идентификатор"),
                              (fixture(duplicate=True), "конфликт идентификатора")):
            self.project(data, ENUM)
            self.rejected(message)
        tree = tree_with_type()
        tree[-1][1] = str(2**32)
        self.project(sample(tree), ATTR)
        self.rejected("CRC")
        tree.pop()
        self.project(sample(tree), ENUM)
        self.rejected("CRC")
        tree[0][3] = "7121"
        self.project(sample(tree), BROWSER, handlers=HANDLERS)
        self.rejected("MainDataContDef")

    def test_foreign_index_and_run(self):
        self.src.write_bytes(fixture(first="600"))
        md77.extract(self.src, self.folder)
        self.project(fixture(), ENUM)
        self.rejected("Индекс.*другого шаблона")
        self.rejected("реорганизации", allow_schema=False)

    def test_schema_requires_an_integer_index_version(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), ENUM)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        for version in (True, 1.0, 2.0):
            with self.subTest(version=version):
                path.write_text(json.dumps(index | {"schema_version": version}), "utf-8")
                self.rejected("modules.json.*версия индекса")
        path.write_text(json.dumps(index | {"schema_version": 1}), "utf-8")
        self.build_checked({META})

    def test_duplicate_index_keys_even_if_last_value_matches(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        wrong = "0" * 64
        for key, value in (("schema_version", 3), ("md", {"sha256": wrong}), ("sha256", wrong)):
            with self.subTest(key=key):
                marker = json.dumps(key) + ":"
                text = json.dumps(index).replace(marker, marker + json.dumps(value) + "," + marker, 1)
                path.write_text(text, "utf-8")
                self.rejected(f"modules.json.*повторяется ключ {key}")

    def test_duplicate_module_files_and_stream_paths_in_index(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        module = next(row for row in index["modules"] if row["file"] == DOC_MODULE)
        for changes in ({}, {"file": DOC_MODULE.upper(), "path": "Other"},
                        {"file": "Other.1s", "path": CHECK_MODULE.upper()}):
            with self.subTest(changes=changes):
                duplicate = module | {"sha256": "0" * 64} | changes
                path.write_text(json.dumps(index | {"modules": [duplicate, *index["modules"]]}), "utf-8")
                self.rejected("modules.json.*повторяется.*модуля")
        path.write_text(json.dumps(index), "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_index_must_map_changed_file_to_its_own_stream(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        rows = {row["file"]: row for row in index["modules"]}
        rows[DOC_MODULE]["path"], rows[CARD_FILE]["path"] = CARD_MODULE, CHECK_MODULE
        path.write_text(json.dumps(index), "utf-8")
        self.rejected("modules.json.*путь.*Document_Number238")
        rows[CARD_FILE]["path"] = CARD_MODULE
        rows[DOC_MODULE]["path"] = CHECK_MODULE.upper()
        path.write_text(json.dumps(index), "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE})
        del rows[DOC_MODULE]["path"]
        path.write_text(json.dumps(index | {"schema_version": 1}), "utf-8")
        self.dst = self.root / "v1.MD"
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_index_path_checked_for_module_generated_by_form(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), ENUM)
        self.add_tabs(CARD_FILE, ELEMENT)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        next(row for row in index["modules"] if row["file"] == CARD_FILE)["path"] = "Other/MD Programm text"
        path.write_text(json.dumps(index), "utf-8")
        self.rejected("modules.json.*путь.*Subconto_Number133")

    def test_schema_index_identifies_malformed_stream_records(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        for section, digest in (("modules", "sha256"), ("forms", "dialog_sha256")):
            row = index[section][0]
            for key in ("file", "path", digest):
                with self.subTest(section=section, key=key):
                    rows = [row | {key: None}, *index[section][1:]]
                    path.write_text(json.dumps(index | {section: rows}), "utf-8")
                    self.rejected(rf"modules.json.*{section}\[0\]\.{key}.*строка")
            for rows, message in (({}, "массив"), ([None], "объект")):
                with self.subTest(section=section, rows=rows):
                    path.write_text(json.dumps(index | {section: rows}), "utf-8")
                    self.rejected(f"modules.json.*{section}.*{message}")

    def test_index_dialog_path_and_original_hash_for_browser(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        check = next(row for row in index["forms"] if row["path"] == DOCUMENT)
        card = next(row for row in index["forms"] if row["path"] == ELEMENT)
        for rows, message in (
                ([check | {"path": ELEMENT}, card | {"path": DOCUMENT}], "путь.*Document_Number238"),
                ([check | {"dialog_sha256": "0" * 64}, card], "dialog_sha256.*ЧекККМ"),
                ([check, card, check | {"file": check["file"].upper()}], "повторяется файл формы"),
                ([check, card | {"path": DOCUMENT.upper()}], "повторяется путь.*формы")):
            with self.subTest(message=message):
                path.write_text(json.dumps(index | {"forms": rows}), "utf-8")
                self.rejected("modules.json.*" + message)
        check["path"] = DOCUMENT.upper()
        path.write_text(json.dumps(index), "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE})
        del index["forms"]
        index["schema_version"] = 1
        path.write_text(json.dumps(index), "utf-8")
        self.dst = self.root / "v1.MD"
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_ordinary_dialog_edit_checks_form_index_only_in_schema_project(self):
        self.src.write_bytes(fixture())
        md77.extract(self.src, self.folder)
        path = self.folder / md77.INDEX
        index = json.loads(path.read_text("utf-8"))
        card = next(row for row in index["forms"] if row["path"] == ELEMENT)
        card["dialog_sha256"] = "0" * 64
        path.write_text(json.dumps(index), "utf-8")
        desc = (self.folder / CARD_FILE).with_suffix(".json")
        data = json.loads(desc.read_text("utf-8"))
        data["form"]["caption"] = "Учебная карточка"
        desc.write_text(form77.dumps(data), "utf-8")
        plain = md77.build(self.src, self.folder, None)
        self.assertEqual([row["path"] for row in plain["changed_forms"]], [ELEMENT])
        self.project(fixture(), ENUM)
        self.rejected("modules.json.*dialog_sha256.*Номенклатура")

    def test_malformed_register_is_blocked_before_attribute_lookup(self):
        for operations in ((ATTR,), (BROWSER,), ALL):
            with self.subTest(operations=operations):
                tree = tree_with_type() if operations == (ATTR,) else metadata77.Metadata(fixture())._tree
                tree.insert(-1, ["Registers", ["312"]])
                self.project(sample(tree, module=HANDLERS), *operations)
                self.rejected("неизвестная запись.*Registers")
        before = snapshot(self.root)
        args = ["--template", str(self.src), "--modules", str(self.folder)]
        for command, extra in (("md-plan", []), ("md-build", ["--output", str(self.dst)])):
            errors = StringIO()
            with self.subTest(command=command), redirect_stderr(errors), patch.object(md77, "_publish") as publish:
                self.assertEqual(md77.main(command, args + extra), 2)
                report = json.loads(errors.getvalue())
                self.assertEqual((report["operation"], report["status"]), (command, "blocked"))
                self.assertIn("Registers", report["error"])
                self.assertIs(report["platform_checked"], False)
                publish.assert_not_called()
                self.assertEqual(snapshot(self.root), before)

    def test_run_disallows_even_a_browser_only_project(self):
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        self.rejected("run.*schema77.json", allow_schema=False)

    def test_binding_includes_other_streams_even_for_a_parsed_spec(self):
        tree = tree_with_type()
        self.project(sample(tree), ATTR)
        original = metadata77.load(self.src)
        spec = schema77.specification((self.folder / schema77.PROJECT).read_bytes(), original)
        self.src.write_bytes(sample(tree, module="// другая версия\r\n"))
        other = metadata77.load(self.src)
        self.assertEqual(original.stream, other.stream)
        self.assertNotEqual(original.sha256, other.sha256)
        self.rejected("SHA-256")
        with self.assertRaisesRegex(ert.ErtError, "SHA-256"):
            schema77.prepare(other, spec)

    def test_bad_attribute_references_and_owners(self):
        self.project(fixture(), ATTR)
        self.rejected("нет перечисления")
        spec = self.project(fixture(), ATTR, ENUM)
        for key, value, message in (("enum", "НетТакого", "нет перечисления"),
                                    ("enum", "Номенклатура", "нет перечисления"),
                                    ("catalog", "ЧекККМ", "нет справочника"),
                                    ("name", "код", "имя реквизита")):
            with self.subTest(key=key, value=value):
                self.save(spec | {ATTR: spec[ATTR] | {key: value}})
                self.rejected(message)
        tree = tree_with_type()
        schema77.section(tree, "SbCnts")[1][4] = "999"
        self.project(sample(tree), ATTR)
        self.rejected("владелец")

    def test_builtin_object_attributes_in_both_languages(self):
        for operation, names, message in (
                (ATTR, ("Код", "cOdE", "Owner", "Description", "Parent"), "имя реквизита"),
                (BROWSER, ("НомерДок", "DocNum", "DocDate", "НомерСтроки", "LINENUM",
                           "Операция", "Operation", "ВремяДок"), "перекроет реквизит")):
            spec = self.project(sample(tree_with_type(), module=HANDLERS), operation)
            for name in names:
                with self.subTest(operation=operation, name=name):
                    self.save(spec | {operation: spec[operation] | {"name": name}})
                    self.rejected(message)

    def test_builtin_form_attributes_in_both_languages(self):
        data = sample(tree_with_type(), module=HANDLERS)
        for operation in (ATTR, BROWSER):
            spec = self.project(data, operation)
            for name in ("Форма", "fORm", "СтрокаДействийФормы", "sTringformactions"):
                with self.subTest(operation=operation, name=name):
                    self.save(spec | {operation: spec[operation] | {"name": name}})
                    self.rejected(f"(реквизит|колонк).*{name}")

    def test_form_context_in_demo_card_and_browser_handlers(self):
        self.prepare_demo()
        spec = json.loads((self.folder / schema77.PROJECT).read_bytes())
        card = self.folder / CARD_FILE
        code = card.read_text("utf-8")
        self.assertIn("Форма.ТолькоПросмотр()", code)
        card.write_text(code.replace(spec[ATTR]["name"], "Форма"), "utf-8")
        self.save(spec | {ATTR: spec[ATTR] | {"name": "Форма"}})
        self.rejected("имя реквизита.*Форма")
        card.write_text(code, "utf-8")
        for key, name in (("function", "Form"), ("procedure", "СтрокаДействийФормы")):
            with self.subTest(key=key):
                (self.folder / DOC_MODULE).write_text(HANDLERS.replace(spec[BROWSER][key], name), "utf-8")
                self.save(spec | {BROWSER: spec[BROWSER] | {key: name}})
                self.rejected(f"имя обработчика {name}.*контекст")

    def test_column_conflicts_with_form_table_and_named_area(self):
        data = with_worksheet("статусМАРКИ")
        spec = self.project(data, BROWSER)
        for name in ("СтатусМарки", "Таблица", "Table"):
            with self.subTest(name=name):
                self.save(spec | {BROWSER: spec[BROWSER] | {"name": name}})
                self.rejected("имя колонки.*контекст")
        # The profile selects Page.2. The names from Page.1 are outside this form's context.
        self.project(with_worksheet("СтатусМарки", selected="Page.2"), BROWSER)
        self.build_checked({DOCUMENT})

    def test_browser_dependencies_and_name_conflicts(self):
        spec = self.project(fixture(), BROWSER, handlers=HANDLERS)
        for key, value, message in (("document", "Неизвестный", "нет документа"),
                                    ("after", "НетПоля", "табличной части"),
                                    ("preserve", "НетПоля", "табличной части"),
                                    ("after", "маркаBase64", "совпадают"),
                                    ("name", "Количество", "перекроет реквизит"),
                                    ("name", "НомерДок", "перекроет реквизит"),
                                    ("name", "выбДатаНач", "занято элементом"),
                                    ("caption", "марка", "колонка уже существует"),
                                    ("function", "ПредложитьСканирование", "обработчика"),
                                    ("procedure", "НеОбъявлена", "обработчика")):
            with self.subTest(key=key, value=value):
                self.save(spec | {BROWSER: spec[BROWSER] | {key: value}})
                self.rejected(message)

    def test_browser_name_and_caption_share_column_lookup(self):
        spec = self.project(fixture(), BROWSER, handlers=HANDLERS)
        for key, value in (("name", "мАрКа"), ("caption", "МаркаBase64")):
            with self.subTest(key=key):
                self.save(spec | {BROWSER: spec[BROWSER] | {key: value}})
                self.rejected(f"колонка уже существует.*{value}")
        for caption in ("количество", "МАРКАbase64"):
            with self.subTest(caption=caption):
                self.project(with_price_column("242", caption=caption), BROWSER)
                self.rejected("неоднозначна.*колонка")

    def test_browser_checks_all_nonzero_column_bindings(self):
        for kind in ("1CEDIT", "BMASKED"):
            for number in ("999", "133", "241", "не число"):
                with self.subTest(kind=kind, number=number):
                    self.project(with_price_column(number, kind=kind), BROWSER)
                    self.rejected(f"привязки колонки Цена.*{number}")
        self.project(with_price_column("242", kind="BMASKED", data_type=("E", "0", "0", "133")), BROWSER)
        self.rejected("тип.*Цена.*E/133")

    def test_browser_preserves_other_valid_bound_columns(self):
        for kind, data_type in (("1CEDIT", ("N", "12", "2", "0")), ("BMASKED", ("E", "0", "0", "310"))):
            with self.subTest(kind=kind):
                data = with_price_column("242", kind=kind, data_type=data_type)
                self.project(data, BROWSER)
                self.dst = self.root / f"{kind}.MD"
                self.build_checked({DOCUMENT})
                self.assertEqual(columns(streams_of(self.dst.read_bytes())[DOCUMENT])[-1][7:9], ["Цена", "242"])

    def test_other_bound_column_cannot_be_shadowed_in_final_module(self):
        code = handlers_returning("Строка(Цена)")
        for kind in ("1CEDIT", "BMASKED"):
            data = with_price_column("242", kind=kind)
            for declaration, conflict in (
                    ("Перем цЕНА;", "переменной"),
                    ("Процедура Цена() КонецПроцедуры", "подпрограммой"),
                    ("Function ЦЕНА() Return 1; EndFunction", "подпрограммой")):
                with self.subTest(kind=kind, declaration=declaration):
                    self.project(data, BROWSER, handlers=declaration + "\n" + code)
                    self.rejected(f"колонки Цена.*{conflict} модуля")
        other = "Процедура Проба(Цена)\nКонецПроцедуры\n"
        self.project(data, BROWSER, handlers=other + code)
        self.build_checked({DOCUMENT, CHECK_MODULE})
        self.assertEqual(columns(streams_of(self.dst.read_bytes())[DOCUMENT])[-1][7:9], ["Цена", "242"])

    def test_browser_rejects_unresolved_types_of_both_bound_fields(self):
        for pos, name in ((1, "Количество"), (2, "МаркаBase64")):
            for code, number in (("E", "133"), ("E", "0"), ("E", "999"), ("B", "310"),
                                 ("O", "133"), ("T", "238"), ("K", "310"), ("P", "310")):
                with self.subTest(field=name, code=code, number=number):
                    tree = tree_with_type()
                    fields = schema77.section(schema77.section(tree, "Documents")[1], "Table Fields")
                    fields[pos][4:8] = [code, "0", "0", number]
                    self.project(sample(tree, module=HANDLERS), BROWSER)
                    self.rejected(f"тип.*{name}.*{code}/{number}")

    def test_browser_checks_reference_controls_with_and_without_form_edit(self):
        path = (self.folder / DOC_MODULE).with_suffix(".json")
        for edited in (False, True):
            for code, number in (("E", "133"), ("B", "310"), ("E", "0"), ("O", "999")):
                with self.subTest(code=code, number=number, edited=edited):
                    tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
                    field = schema77.section(tree, "Controls")[3]
                    field[form77.TYPE], field[form77.OBJECT] = code, number
                    text = form77.serialize_dialog(tree)
                    data = sample(tree_with_type(), module=HANDLERS, dialog=text)
                    self.project(data, BROWSER)
                    if edited:
                        desc = form77.describe(text, metadata77.Metadata(data))
                        desc["form"]["caption"] = "Учебный чек"
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(form77.dumps(desc), "utf-8")
                    self.rejected(f"4154.*{code}/{number}")

    def test_browser_preserves_valid_reference_controls(self):
        for code, number in (("E", "310"), ("O", "0"), ("B", "133")):
            with self.subTest(code=code, number=number):
                tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
                field = schema77.section(tree, "Controls")[3]
                field[form77.TYPE], field[form77.OBJECT] = code, number
                data = sample(tree_with_type(), module=HANDLERS, dialog=form77.serialize_dialog(tree))
                self.project(data, BROWSER)
                self.dst = self.root / f"valid-{code}.MD"
                _, new = self.build_checked({DOCUMENT})
                text = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
                self.assertEqual(schema77.section(ert.parse_dialog(text), "Controls")[3], field)
                kinds = form77.kinds(text, new, new)
                if number == "0":
                    self.assertEqual(kinds, [])
                else:
                    self.assertEqual(kinds[0]["object"], metadata77.type_name(code, int(number), new))
                    self.assertEqual(kinds[0]["target_object_id"], int(number))

    def test_browser_reference_kinds_and_readback(self):
        for i, (code, number) in enumerate((("B", "133"), ("O", "238"), ("E", "310"),
                                            *((code, "0") for code in metadata77.ANY))):
            with self.subTest(code=code, number=number):
                tree = tree_with_type()
                fields = schema77.section(schema77.section(tree, "Documents")[1], "Table Fields")
                fields[1][4:8] = [code, "0", "0", number]
                fields[2][4:8] = ["E", "0", "0", "310"]
                self.dst = self.root / f"ref{i}.MD"
                self.project(sample(tree, module=HANDLERS), BROWSER)
                plan, _ = self.build_checked({DOCUMENT})
                fields[2][7] = "133"
                with self.assertRaisesRegex(ert.ErtError, "тип.*МаркаBase64.*E/133"):
                    schema77.verify(metadata77.Metadata(sample(tree)), plan)

    def test_bad_browser_rows(self):
        for row, column, value, message in ((1, 8, "241", "привязки колонки Количество"),
                                            (2, 8, "240", "привязки колонки МаркаBase64"),
                                            (2, 7, "количество", "повтор номера или имени"),
                                            (2, 4, "4152", "повтор номера или имени"),
                                            (2, 4, "65535", "нет свободного номера"),
                                            (1, 6, "ПредложитьСканирование ( )", "уже присутствует")):
            with self.subTest(row=row, column=column, value=value):
                tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
                fixed = schema77.section(schema77.section(tree, "Browser"), "Fixed")
                fixed[row][column] = value
                self.project(sample(tree_with_type(), dialog=form77.serialize_dialog(tree)), BROWSER, handlers=HANDLERS)
                self.rejected(message)

    def test_missing_form_or_module(self):
        tree = tree_with_type()
        self.project(sample(tree, module=None), BROWSER)
        self.rejected("Нет формы или модуля")
        self.project(sample(tree, module=HANDLERS, dialog=DIALOG), BROWSER)
        self.rejected("нет раздела Browser")
        schema77.section(tree, "Documents")[1][0] = "239"
        self.project(sample(tree, module=HANDLERS), BROWSER)
        self.rejected("Нет формы или модуля")

    def test_handlers_in_final_module(self):
        source = sample(tree_with_type(), module=HANDLERS)
        for bad in ("// только комментарий", HANDLERS + HANDLERS,
                    "Функция ПредложитьСканирование() Далее;\n" + HANDLERS,
                    "Процедура ПредложитьСканирование(Режим) Далее;\n" + HANDLERS,
                    HANDLERS.replace("Марки()", "Марки(Параметр)"),
                    HANDLERS.replace("Сканирование()", "Сканирование(Параметр)"),
                    HANDLERS.replace("()\nКонецПроцедуры", "() Далее;")):
            with self.subTest(module=bad):
                self.project(source, BROWSER, handlers=bad)
                self.rejected("обработчика")

    def test_column_name_must_be_free_in_final_module(self):
        for name, prefix in ((self.full[BROWSER]["function"].lower(), ""),
                             (self.full[BROWSER]["procedure"], ""),
                             ("СтатусМарки", "Перем Счетчик, статусмарки Экспорт;\n")):
            with self.subTest(name=name):
                spec = self.project(sample(tree_with_type(), module=HANDLERS), BROWSER, handlers=prefix + HANDLERS)
                spec[BROWSER]["name"] = name
                self.save(spec)
                self.rejected("имя колонки.*модул")

    def test_handler_name_conflicts_with_module_variable(self):
        for key in ("function", "procedure"):
            with self.subTest(key=key):
                name = self.full[BROWSER][key]
                code = f"Перем Другое, {name.lower()} Экспорт;\n" + HANDLERS
                self.project(fixture(), BROWSER, handlers=code)
                self.rejected(f"имя обработчика {name}.*переменн")

    def test_module_variable_cannot_shadow_after_or_preserve(self):
        for key, declaration in (("preserve", "Перем мАрКаBase64;"),
                                 ("after", "Var Другое, кОЛИЧЕСТВО Export;")):
            with self.subTest(key=key):
                self.project(fixture(), BROWSER, handlers=declaration + "\n" + HANDLERS)
                self.rejected(f"колонки {self.full[BROWSER][key]}.*переменн")

    def test_routines_cannot_shadow_after_or_preserve(self):
        for key, name in (("after", "кОЛИчЕство"), ("preserve", "мАрКаBase64")):
            for code in (f"Процедура {name}()\nКонецПроцедуры\n",
                         f"Function {name}() Export\nReturn 1;\nEndFunction\n"):
                with self.subTest(key=key, code=code):
                    self.project(fixture(), BROWSER, handlers=code + HANDLERS)
                    self.rejected(f"колонки {self.full[BROWSER][key]}.*{key}.*модул")

    def test_protected_columns_use_final_module_scope(self):
        original = "Процедура кОличество()\nКонецПроцедуры\n"
        final = "Процедура Проверить(Количество, МаркаBase64)\nКонецПроцедуры\n"
        self.project(sample(tree_with_type(), module=original), BROWSER, handlers=final + HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def check_column_conflict(self, data, error, expression="Строка(Количество) + МаркаBase64"):
        self.project(data, BROWSER, handlers=handlers_returning(expression))
        before = snapshot(self.root)
        args = ["--template", str(self.src), "--modules", str(self.folder)]
        for command, extra in (("md-plan", []), ("md-build", ["--output", str(self.dst)])):
            errors = StringIO()
            with self.subTest(command=command), patch.object(md77, "_publish", return_value={}) as publish:
                with redirect_stdout(StringIO()), redirect_stderr(errors):
                    code = md77.main(command, args + extra)
                self.assertEqual((code, publish.call_count), (2, 0))
                report = json.loads(errors.getvalue())
                self.assertEqual((report["operation"], report["status"]), (command, "blocked"))
                self.assertRegex(report["error"], error)
                self.assertIs(report["platform_checked"], False)
                self.assertFalse(self.dst.exists())
                self.assertEqual(snapshot(self.root), before)

    def test_protected_columns_conflict_with_existing_control(self):
        for key in ("after", "preserve"):
            name = self.full[BROWSER][key]
            for identifier in (name, name.swapcase()):
                with self.subTest(identifier=identifier):
                    data = with_control_name(fixture(), identifier)
                    self.check_column_conflict(data, f"имя колонки {name}.*{key}.*элементом формы")

    def test_protected_columns_conflict_with_selected_area(self):
        for key in ("after", "preserve"):
            name = self.full[BROWSER][key]
            for area in (name, name.swapcase()):
                with self.subTest(area=area):
                    self.check_column_conflict(with_worksheet(area), f"имя колонки {name}.*{key}.*таблиц")

    def test_protected_columns_and_other_fixed_columns_share_form_context(self):
        for kind, data in (("bound", with_price_column("242")),
                           ("computed", with_computed_column("Строка(Количество)"))):
            self.dst = self.root / f"{kind}.MD"
            with self.subTest(kind=kind, source="control"):
                self.check_column_conflict(with_control_name(data, "цЕНА"), "колонки Цена.*элементом формы",
                                           "Строка(Цена)")
            with self.subTest(kind=kind, source="area"):
                streams = streams_of(with_worksheet("цЕНА")) | streams_of(data)
                self.check_column_conflict(md_bytes(modules={}, extra=streams), "колонки Цена.*таблиц", "Строка(Цена)")
            with self.subTest(kind=kind, source="unselected"):
                streams = streams_of(with_worksheet("цЕНА", selected="Page.2")) | streams_of(data)
                self.project(md_bytes(modules={}, extra=streams), BROWSER, handlers=handlers_returning("Строка(Цена)"))
                self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_protected_columns_ignore_unselected_areas(self):
        data = with_worksheet("Количество", "МаркаBase64", selected="Page.2")
        self.project(data, BROWSER, handlers=handlers_returning("Строка(Количество) + МаркаBase64"))
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_protected_columns_allow_unrelated_control_rename(self):
        data = fixture()
        self.project(data, BROWSER, handlers=handlers_returning("Строка(Количество) + МаркаBase64"))
        desc = form77.describe(ert.decode_dialog(streams_of(data)[DOCUMENT]), metadata77.Metadata(data))
        field = next(c for c in desc["controls"] if c["id"] == 4154)
        field["identifier"] = "НачальнаяДата"
        (self.folder / DOC_MODULE).with_suffix(".json").write_text(form77.dumps(desc), "utf-8")
        _, new = self.build_checked({DOCUMENT, CHECK_MODULE})
        dialog = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(form77.describe(dialog, new)["controls"], desc["controls"])

    def test_local_variables_do_not_shadow_form_columns(self):
        other = "Процедура Другая()\nПерем Количество, МаркаBase64;\nКонецПроцедуры\n"
        self.project(fixture(), BROWSER, handlers=other + HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_both_handler_names_must_be_free_in_dialog(self):
        data = with_worksheet("ПечатьИтога")
        for key in ("function", "procedure"):
            for name in ("ВыбДатаНач", "количество", "Table", "ПЕЧАТЬИТОГА"):
                with self.subTest(key=key, name=name):
                    code = HANDLERS.replace(self.full[BROWSER][key], name)
                    spec = self.project(data, BROWSER, handlers=code)
                    spec[BROWSER][key] = name
                    self.save(spec)
                    self.rejected(f"имя обработчика {name}.*контекст")

    def test_handler_names_cannot_shadow_document_attributes(self):
        tree = tree_with_type()
        doc = schema77.section(tree, "Documents")[1]
        doc.append(["Head Fields", ["242", "ШапкаЧека", "", "", "N", "8", "0", "0"]])
        tree.insert(-1, [metadata77.GENERAL, ["243", "ОбщееПоле", "", "", "S", "8", "0", "0"]])
        schema77.section(doc, "Table Fields").append(["244", "ПолеСтроки", "", "", "N", "8", "0", "0"])
        data = sample(tree)
        for key in ("function", "procedure"):
            for name in ("НомерДок", "DocNum", "ВремяДок", "шапкаЧека", "ОбщееПоле", "ПОЛЕСТРОКИ"):
                with self.subTest(key=key, name=name):
                    code = HANDLERS.replace(self.full[BROWSER][key], name)
                    spec = self.project(data, BROWSER, handlers=code)
                    spec[BROWSER][key] = name
                    self.save(spec)
                    self.rejected(f"имя обработчика {name}.*контекст")

    def test_column_conflicts_on_either_side_of_forward_declaration(self):
        forward = "Процедура ПредложитьСканирование() Далее;\n"
        variable = "Перем СтатусМарки;\n"
        for prefix in (variable + forward, forward + variable, forward + "Var Номера[2], статусмарки Export;\n"):
            with self.subTest(prefix=prefix):
                self.project(fixture(), BROWSER, handlers=prefix + HANDLERS)
                self.rejected("имя колонки СтатусМарки.*модул")
        code = HANDLERS.replace("КонецПроцедуры", variable + "КонецПроцедуры")
        self.project(fixture(), BROWSER, handlers=forward + "// " + variable + code)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_keywords_cannot_be_handler_or_parameter_names(self):
        for key in ("procedure", "function"):
            with self.subTest(key=key):
                code = HANDLERS.replace(self.full[BROWSER][key], "ElseIf")
                spec = self.project(fixture(), BROWSER, handlers=code)
                spec[BROWSER][key] = "eLSeIf"
                self.save(spec)
                self.rejected("недопустимое имя eLSeIf")
        self.project(fixture(), BROWSER, handlers=HANDLERS.replace("Марки()", "Марки(ElseIf = 0)"))
        self.rejected("параметр обработчика")

    def test_wrong_return_kind_in_selected_handlers(self):
        for code in (HANDLERS.replace("Возврат ?(", "Возврат; // ?("),
                     HANDLERS.replace("КонецПроцедуры", "Возврат 1; КонецПроцедуры")):
            with self.subTest(code=code):
                self.project(fixture(), BROWSER, handlers=code)
                self.rejected("обработчика.*L7722")
        # A routine neither selected nor called by the dialog is outside this check.
        self.project(fixture(), BROWSER, handlers="Процедура Другая() Возврат 1; КонецПроцедуры\n" + HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_selected_handler_calls_use_final_signatures(self):
        price = "Функция ЦенаПозиции(Товар)\nВозврат 5;\nКонецФункции\n"
        for expression, diagnostic in (("Сообщить(5)", "L7722.*Сообщить"), ("ПериодСтр()", "L7721.*ПериодСтр"),
                                       ("ЦенаПозиции()", "L7705.*ЦенаПозиции"),
                                       ("Строка(ЦенаПозиции())", "L7705.*ЦенаПозиции")):
            with self.subTest(expression=expression):
                self.project(fixture(), BROWSER, handlers=price + handlers_returning(expression))
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*{diagnostic}")
        bad = HANDLERS.replace("КонецПроцедуры", "Сообщить(ЦенаПозиции());\nКонецПроцедуры")
        self.project(fixture(), *ALL, handlers=price + bad)
        self.rejected("ПредложитьСканирование.*L7705.*ЦенаПозиции")
        # Calls in an unrelated routine, comments, strings and qualified methods are outside the check.
        other = "Процедура Другая() Сообщить(ЦенаПозиции()); КонецПроцедуры\n"
        valid = handlers_returning('ЦенаПозиции(Объект.ЦенаПозиции()) + "ПериодСтр()"')
        self.project(fixture(), *ALL, handlers=other + price + valid + "// ПериодСтр()\n")
        self.build_checked({META, DOCUMENT, CHECK_MODULE})

    def test_handler_calls_use_exports_then_local_overrides(self):
        price = "Функция ЦенаПозиции(Товар = 0) Экспорт\nВозврат 5;\nКонецФункции\n"
        code = handlers_returning("ЦенаПозиции()")
        data = sample(tree_with_type(), module=code, global_module=price)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(price.replace(" = 0", ""), "utf-8")
        self.rejected("ПолучитьСтатусПроверкиМарки.*L7705.*ЦенаПозиции")
        path.write_text(price.replace(" Экспорт", ""), "utf-8")
        self.rejected("ПолучитьСтатусПроверкиМарки.*L7704.*ЦенаПозиции")
        path.write_text(price.replace(" = 0", ""), "utf-8")
        self.project(data, BROWSER, handlers=price.replace(" Экспорт", "") + code)
        self.build_checked({DOCUMENT, CHECK_MODULE, md77.GLOBAL})

    def test_referenced_export_body_uses_its_own_module(self):
        price = "Функция ЦенаПозиции() Экспорт\nВозврат Ставка();\nКонецФункции\n"
        rate = "Функция Ставка()\nВозврат 5;\nКонецФункции\n"
        data = with_computed_column("ЦенаПозиции()", module=HANDLERS + rate, global_module=price + rate)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(price + rate.replace("()", "(Товар)"), "utf-8")
        self.rejected("ЦенаПозиции.*глобальный модуль.*L7705.*Ставка")
        path.write_text(price + rate.replace("()", "(Товар = 0)"), "utf-8")
        self.build_checked({DOCUMENT, md77.GLOBAL})

    def test_handler_cannot_call_invalid_or_ambiguous_helper(self):
        valid = "Функция ЦенаПозиции(Знач Товар = 1) Экспорт\nВозврат 5;\nКонецФункции\n"
        handler = handlers_returning("ЦенаПозиции()")
        for shared in (False, True):
            for code, error in ((valid.replace("= 1", "= "), "параметр"),
                                ("Перем цЕНАпОЗИЦИИ;\n" + valid, "переменной"),
                                (valid * 2, "L7703")):
                with self.subTest(shared=shared, error=error):
                    local, exported = ("", code) if shared else (code, "")
                    self.project(sample(tree_with_type(), module=handler + local, global_module=exported), BROWSER)
                    self.rejected(error)
        self.project(sample(tree_with_type(), module=handler, global_module=valid), BROWSER)
        self.build_checked({DOCUMENT})

    def test_handler_dependencies_respect_global_scope_and_cycles(self):
        local = "Перем Ставка;\n" + handlers_returning("ЦенаПозиции()")
        exported = "Функция ЦенаПозиции() Экспорт\nВозврат Ставка(0);\nКонецФункции\n"
        helper = ("Функция Ставка(Номер)\nЕсли Номер > 0 Тогда Возврат Ставка(Номер - 1); КонецЕсли;\n"
                  "Возврат 5;\nКонецФункции\n")
        unused = "Функция Другая() Возврат Сообщить(5); КонецФункции\n"
        data = sample(tree_with_type(), module=local, global_module=exported + helper + unused)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(exported + helper.replace("Возврат 5;", "Возврат Сообщить(5);"), "utf-8")
        self.rejected("Ставка.*глобальный модуль.*L7722.*Сообщить")
        path.write_text(exported + helper + unused, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_method_name_after_export_removed(self):
        for name in ("ПолучитьЗначение", "ДобавитьЗначение", "GetValue", "AddValue"):
            with self.subTest(name=name):
                exported = f"Функция {name}(Товар) Экспорт\nВозврат 5;\nКонецФункции\n"
                code = handlers_returning(f"{name}(1)")
                self.project(sample(tree_with_type(), module=code, global_module=exported), BROWSER)
                (self.folder / "ГлобальныйМодуль.1s").write_text(exported.replace(" Экспорт", ""), "utf-8")
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*L7704.*{name}")

    def test_browser_method_name_after_local_function_removed(self):
        for name in ("ПолучитьЗначение", "ДобавитьЗначение"):
            with self.subTest(name=name):
                local = f"Функция {name}(Товар)\nВозврат 5;\nКонецФункции\n"
                code = handlers_returning(f"{name}(1)")
                self.project(sample(tree_with_type(), module=local + code), BROWSER, handlers=code)
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*L7704.*{name}")

    def test_browser_method_names_resolve_to_visible_functions(self):
        local = "Функция ПолучитьЗначение(Товар) Возврат 5; КонецФункции\n"
        exported = ("Функция ПолучитьЗначение() Экспорт Возврат 0; КонецФункции\n"
                    "Функция ДобавитьЗначение(Товар) Экспорт Возврат Товар; КонецФункции\n")
        code = handlers_returning("ДобавитьЗначение(пОЛУЧИТЬзНАЧЕНИЕ(1))")
        data = sample(tree_with_type(), module=local + code, global_module=exported)
        self.project(data, BROWSER)
        self.build_checked({DOCUMENT})

    def test_browser_method_in_nested_helper_of_retained_column(self):
        local = "Функция ПолучитьЗначение(Товар) Возврат 5; КонецФункции\n"
        helpers = ("Функция Стоимость() Возврат Строка(ЦенаПозиции()); КонецФункции\n"
                   "Функция ЦенаПозиции() Возврат Строка(получитьЗначение(1)); КонецФункции\n")
        data = with_computed_column("Стоимость()", module=local + helpers + HANDLERS)
        self.project(data, BROWSER, handlers=helpers + HANDLERS)
        self.rejected("ЦенаПозиции.*модуль формы.*L7704.*получитьЗначение")
        (self.folder / DOC_MODULE).write_text(local + helpers + HANDLERS, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_method_context_does_not_follow_export_to_global_module(self):
        entry = "Функция Стоимость() Экспорт Возврат ЦенаПозиции(); КонецФункции\n"
        helper = "Функция ЦенаПозиции() Возврат Строка(ПолучитьЗначение(1)); КонецФункции\n"
        private = "Функция ПолучитьЗначение(Товар) Возврат 5; КонецФункции\n"
        code = private + handlers_returning("Стоимость()")
        data = sample(tree_with_type(), module=code, global_module=private + helper + entry)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        for call in ("ПолучитьЗначение(1)", "КоличествоСтрок()", "Модифицированность()"):
            with self.subTest(call=call):
                path.write_text(helper.replace("ПолучитьЗначение(1)", call) + entry, "utf-8")
                self.rejected(f"ЦенаПозиции.*глобальный модуль.*L7704.*{call.split('(')[0]}")
        path.write_text(private + helper + entry, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_method_context_and_qualified_calls(self):
        for name in ("ТекущийЭлемент", "ТолькоПросмотр", "ПолучитьОтбор"):
            with self.subTest(name=name):
                self.project(fixture(), BROWSER, handlers=handlers_returning(f"{name}()"))
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*L7704.*{name}")
        code = handlers_returning('Строка(КоличествоСтрок() + LinesCnt() + Модифицированность())')
        body = ('Активизировать(); АктивизироватьСтроку(1);\n'
                'Список = СоздатьОбъект("СписокЗначений");\n'
                'Список.ДобавитьЗначение(1); Сообщить(Список.ПолучитьЗначение(1));\n'
                'Форма.ТолькоПросмотр();\n')
        self.project(fixture(), BROWSER, handlers=code.replace("КонецПроцедуры", body + "КонецПроцедуры"))
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_method_legacy_aliases_follow_module_scope(self):
        # The lint dictionary also spells CurDate as CurrentDate and LinesCnt as LineCount.
        shared = "Функция ГодЧека() Экспорт Возврат GetYear(CurrentDate()); КонецФункции\n"
        code = handlers_returning("Строка(ГодЧека() + LineCount())")
        self.project(sample(tree_with_type(), module=code, global_module=shared), BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        for name in ("LineCount", "IsPosted", "Post"):
            with self.subTest(name=name):
                path.write_text(shared.replace("GetYear(CurrentDate())", name + "()"), "utf-8")
                self.rejected(f"ГодЧека.*глобальный модуль.*L7704.*{name}")
        path.write_text(shared, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_global_alias_after_local_removal(self):
        for name, rule in (("CurrentDate", "L7721"), ("ErrorDescription", "L7721"), ("Warning", "L7722")):
            with self.subTest(name=name):
                local = f"Функция {name}(Товар) Возврат Товар; КонецФункции\n"
                code = handlers_returning(f"{name}(1)")
                self.project(sample(tree_with_type(), module=local + code), BROWSER, handlers=code)
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*{rule}.*{name}")
        code = handlers_returning("Строка(CurrentDate()) + ErrorDescription()")
        code = code.replace("КонецПроцедуры", "Warning(1);\nКонецПроцедуры")
        (self.folder / DOC_MODULE).write_text(code, "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_global_alias_after_export_removed(self):
        forward = "Функция CurrentDate(Товар) Экспорт Далее;\n"
        exported = "Функция CurrentDate(Товар) Экспорт Возврат Товар; КонецФункции\n"
        code = handlers_returning("Строка(cURRENTdATE(1))")
        self.project(sample(tree_with_type(), module=code, global_module=forward + exported), BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        for declaration in ("", forward):
            with self.subTest(forward=bool(declaration)):
                path.write_text(declaration + exported.replace(" Экспорт", ""), "utf-8")
                self.rejected("модуль формы.*L7721.*cURRENTdATE.*допустимо 0")
        path.write_text(forward + exported, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_global_alias_inside_exported_handler(self):
        private = "Функция Warning(Текст) Возврат Текст; КонецФункции\n"
        entry = "Функция ЦенаПозиции() Экспорт Возврат Ставка(); КонецФункции\n"
        helper = "Функция Ставка() Возврат Строка(Warning(1)); КонецФункции\n"
        data = with_computed_column("ЦенаПозиции()", module=private + HANDLERS,
                                    global_module=entry + helper + private)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(entry + helper, "utf-8")
        self.rejected("Ставка.*глобальный модуль.*L7722.*Warning")
        path.write_text(entry + helper.replace("Warning(1)", "ErrorDescription(1)"), "utf-8")
        self.rejected("Ставка.*глобальный модуль.*L7721.*ErrorDescription")
        path.write_text(entry + helper + private, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_global_alias_visible_routine_precedes_builtin(self):
        local = "Функция CurrentDate(Товар) Возврат Товар; КонецФункции\n"
        shared = ("Функция CurrentDate() Экспорт Возврат 0; КонецФункции\n"
                  "Функция Warning(Текст) Экспорт Возврат Текст; КонецФункции\n")
        code = handlers_returning("Warning(CurrentDate(1))")
        self.project(sample(tree_with_type(), module=local + code, global_module=shared), BROWSER, handlers=code)
        self.rejected("L7705.*CurrentDate")
        path = self.folder / DOC_MODULE
        path.write_text(local + handlers_returning("CurrentDate()"), "utf-8")
        self.rejected("L7705.*CurrentDate")
        path.write_text(local + code, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_global_alias_argument_ranges(self):
        for call in ("Warning()", "Question(1,2,3,4)", "Question(,2)", "WorkDate(1,2,3)", "BegOfQuarter()",
                     "EndOfQuarter(1,2)", "InputNumber(1,2,3)", "AccPeriodStart(1)", "AccPeriodEnd(1)",
                     "GetTAPosition(1)", "SystemTitle(1,2)", "StrOccurrenceCount(1)", "CurrentDate(1)"):
            with self.subTest(call=call):
                body = f"CurrentDate(); {call};\nКонецПроцедуры"
                self.project(fixture(), BROWSER, handlers=HANDLERS.replace("КонецПроцедуры", body))
                self.rejected(f"ПредложитьСканирование.*L7721.*{call.split('(')[0]}")
        body = ("Warning(1,2); Question(1,2,3); WorkDate(1,2); BegOfQuarter(CurrentDate()); EndOfQuarter(1);\n"
                "InputNumber(1,2,3,4); AccPeriodStart(); AccPeriodEnd(); GetTAPosition(); SystemTitle(1);\n"
                "StrOccurrenceCount(ErrorDescription(),1); Объект.CurrentDate(1);\nКонецПроцедуры")
        self.project(fixture(), BROWSER, handlers=HANDLERS.replace("КонецПроцедуры", body))
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_global_alias_in_retained_formula(self):
        for formula, rule in (("CurrentDate(1)", "L7721"), ("Warning(1)", "L7722")):
            with self.subTest(formula=formula):
                self.project(with_computed_column(formula), BROWSER)
                self.rejected(f"Цена.*{rule}.*{formula.split('(')[0]}")
        self.project(with_computed_column("CurrentDate()"), BROWSER)
        self.build_checked({DOCUMENT})

    def test_browser_global_alias_from_uncorrected_catalog(self):
        # The catalog spelling contains Cyrillic с. The signature table uses Latin c.
        raw = "CommitTransa\u0441tion"
        for name in (raw, "CommitTransaction"):
            with self.subTest(name=name):
                self.project(fixture(), BROWSER, handlers=handlers_returning(f"{name}()"))
                self.rejected(f"L7722.*{name}")
                code = HANDLERS.replace("КонецПроцедуры", f"{name}(1);\nКонецПроцедуры")
                self.project(fixture(), BROWSER, handlers=code)
                self.rejected(f"L7721.*{name}")
        body = f"{raw}(); CommitTransaction();\nКонецПроцедуры"
        self.project(fixture(), BROWSER, handlers=HANDLERS.replace("КонецПроцедуры", body))
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_context_after_local_function_removed(self):
        for name in ("Модифицированность", "Modify"):
            with self.subTest(name=name):
                self.dst = self.root / f"{name}.MD"
                local = f"Функция {name}(Товар) Возврат Товар; КонецФункции\n"
                code = handlers_returning(f"{name}(1)")
                self.project(sample(tree_with_type(), module=local + code), BROWSER, handlers=code)
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*L7709.*{name}.*передано 1.*не больше 0")
                (self.folder / DOC_MODULE).write_text(handlers_returning(f"{name}()"), "utf-8")
                self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_context_after_export_removed(self):
        for name in ("Модифицированность", "Modify"):
            with self.subTest(name=name):
                self.dst = self.root / f"{name}.MD"
                exported = f"Функция {name}(Товар) Экспорт Возврат Товар; КонецФункции\n"
                code = handlers_returning(f"Строка({name.swapcase()}(1))")
                self.project(sample(tree_with_type(), module=code, global_module=exported), BROWSER)
                path = self.folder / "ГлобальныйМодуль.1s"
                path.write_text(exported.replace(" Экспорт", ""), "utf-8")
                self.rejected(f"ПолучитьСтатусПроверкиМарки.*L7709.*{name.swapcase()}")
                path.write_text(exported, "utf-8")
                self.build_checked({DOCUMENT})

    def test_browser_context_export_on_forward_only(self):
        forward = "Функция Modify(Товар) Экспорт Далее;\n"
        implementation = "Функция Modify(Товар) Экспорт Возврат Товар; КонецФункции\n"
        code = handlers_returning("Modify(1)")
        data = sample(tree_with_type(), module=code, global_module=forward + implementation)
        self.project(data, BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(forward + implementation.replace(" Экспорт", ""), "utf-8")
        self.rejected("ПолучитьСтатусПроверкиМарки.*L7709.*Modify")
        path.write_text(forward + implementation, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_context_in_retained_column_helper(self):
        local = "Функция Модифицированность(Номер) Возврат Номер; КонецФункции\n"
        helpers = ("Функция Стоимость() Возврат Ставка(); КонецФункции\n"
                   "Функция Ставка() Возврат Строка(Модифицированность(1)); КонецФункции\n")
        data = with_computed_column("Стоимость()", module=local + helpers + HANDLERS)
        self.project(data, BROWSER, handlers=helpers + HANDLERS)
        self.rejected("Ставка.*модуль формы.*L7709.*Модифицированность")
        (self.folder / DOC_MODULE).write_text(helpers.replace("(1)", "()") + HANDLERS, "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_browser_context_visible_functions_take_precedence(self):
        local = "Функция Модифицированность(Товар) Возврат Товар; КонецФункции\n"
        exported = ("Функция Модифицированность() Экспорт Возврат 0; КонецФункции\n"
                    "Функция Modify(Товар) Экспорт Возврат Товар; КонецФункции\n")
        code = handlers_returning("Modify(Модифицированность(1))")
        self.project(sample(tree_with_type(), module=local + code, global_module=exported), BROWSER, handlers=code)
        path = self.folder / DOC_MODULE
        self.rejected("L7705.*Модифицированность")
        path.write_text(local + code, "utf-8")
        self.build_checked({DOCUMENT})

    def test_browser_context_limits_are_per_call_and_document(self):
        # Other object classes accept КоличествоСтрок(1). A document does not.
        for name, args, limit in (("КоличествоСтрок", "1", 0), ("LinesCnt", "1", 0),
                                  ("LineCount", "1", 0), ("IsPosted", "1", 0), ("Post", "1,2,3", 2),
                                  ("АктивизироватьСтроку", "1,2", 1), ("Activate", "1,2,3", 2)):
            with self.subTest(name=name):
                code = handlers_returning(f"Modify() + {name}({args})")
                self.project(fixture(), BROWSER, handlers=code)
                self.rejected(f"L7709.*{name}.*не больше {limit}")
        self.project(fixture(), BROWSER, handlers=handlers_returning("Modify() + Modify(1)"))
        self.rejected("L7709.*Modify")
        body = "АктивизироватьСтроку(?(Modify(), 1, 2)); Activate(1, 2); Post(1, 2);\n"
        unused = "Процедура Другая() Modify(1); КонецПроцедуры\n"
        code = handlers_returning("Объект.Modify(1) + Модифицированность()")
        self.project(fixture(), BROWSER, handlers=unused + code.replace("КонецПроцедуры", body + "КонецПроцедуры"))
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_malformed_handler_declarations(self):
        optional = HANDLERS.replace("Сканирование()", "Сканирование(Режим = 0)")
        for bad in (optional.replace("Режим = 0", "Режим = "),
                    optional.replace("Режим = 0", "Режим = +"),
                    optional.replace("Режим = 0", "Режим = 0 1"),
                    optional.replace("Режим = 0", "Режим = 0 = 0"),
                    "Процедура ПредложитьСканирование(=0) Далее;\n" + optional,
                    "Процедура ПредложитьСканирование(Режим=) Далее;\n" + optional,
                    optional.replace("Режим = 0", "Режим = 0, режим = 1"),
                    optional.replace("Режим = 0", "Знач = 1"),
                    HANDLERS.replace("КонецПроцедуры", "// КонецПроцедуры"),
                    HANDLERS.replace("КонецФункции", "КонецПроцедуры")):
            with self.subTest(module=bad):
                self.project(fixture(), BROWSER, handlers=bad)
                self.rejected("обработчика")

    def test_valid_forward_and_optional_arguments(self):
        signature = """ПредложитьСканирование(Знач Режим = -1, Текст = "а,б", День = '01.01.2026')"""
        handlers = f"Процедура {signature} Далее;\n" + HANDLERS.replace("ПредложитьСканирование()", signature)
        self.project(fixture(), BROWSER, handlers=handlers)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_existing_calls_must_match_final_handler_signatures(self):
        for key, formula, column in (
                ("procedure", "ПредложитьСканирование(1)", 1),
                ("function", "Сообщить(ПолучитьСтатусПроверкиМарки(1))", 1),
                ("function", "ПолучитьСтатусПроверкиМарки(1)", 2)):
            with self.subTest(formula=formula, column=column):
                name = self.full[BROWSER][key]
                old = HANDLERS.replace(name + "()", name + "(Режим = 0)")
                self.project(with_formula(formula, module=old, column=column), BROWSER, handlers=HANDLERS)
                self.rejected(f"L7705.*{name}.*передано 1, параметров 0")
        self.project(with_formula("Ответ = ПредложитьСканирование(1)"), BROWSER,
                     handlers=HANDLERS.replace("Сканирование()", "Сканирование(Режим = 0)"))
        self.rejected("L7722.*ПредложитьСканирование")

    def test_existing_call_with_compatible_optional_parameter(self):
        formula = "Объект.ПредложитьСканирование(1, 2);предложитьСканирование(1)"
        old = HANDLERS.replace("Сканирование()", "Сканирование(Режим = 0)")
        self.project(with_formula(formula, module=old), BROWSER, handlers=old.replace("Режим = 0", "Режим = 1"))
        self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after=formula + ";ПредложитьСканирование()")

    def test_original_formula_requires_compatible_final_declaration(self):
        old = "Процедура ПересчитатьЧек()\nКонецПроцедуры\n"
        required = old.replace("()", "(Товар)")
        for column, original in ((1, old), (1, old.replace("()", "(Товар = 0)")), (2, old)):
            with self.subTest(column=column, original=original):
                data = with_formula("ПересчитатьЧек()", module=original, column=column)
                self.project(data, BROWSER, handlers=required + HANDLERS)
                self.rejected("L7705.*ПересчитатьЧек.*передано 0, параметров 1")
        function = "Функция ПересчитатьЧек()\nВозврат 1;\nКонецФункции\n"
        self.project(with_formula("Итог = ПересчитатьЧек()", module=function), BROWSER, handlers=old + HANDLERS)
        self.rejected("L7722.*ПересчитатьЧек")

    def test_original_formula_accepts_compatible_final_declaration(self):
        old = "Процедура ПересчитатьЧек()\nКонецПроцедуры\n"
        formula = "Объект.ПересчитатьЧек(1, 2);пЕРЕСЧИТАТЬчЕК()"
        for i, final in enumerate((old, old.replace("()", "(Товар = 0)"))):
            with self.subTest(final=final):
                self.dst = self.root / f"compatible{i}.MD"
                self.project(with_formula(formula, module=old), BROWSER, handlers=final + HANDLERS)
                self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after=formula + ";ПредложитьСканирование()")

    def test_original_formula_cannot_lose_its_local_procedure(self):
        old = "Процедура ПересчитатьЧек()\nКонецПроцедуры\n"
        self.project(with_formula("ПересчитатьЧек()", module=old), BROWSER, handlers=HANDLERS)
        self.rejected("ПересчитатьЧек.*нет.*модул")
        # A method on another object is independent of the removed local procedure.
        formula = "Объект.ПересчитатьЧек()"
        self.project(with_formula(formula, module=old), BROWSER, handlers=HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after=formula + ";ПредложитьСканирование()")

    def test_original_formula_checks_changed_global_exports(self):
        formula = "ПересчитатьЧек()"
        old = "Процедура ПересчитатьЧек() Экспорт\nКонецПроцедуры\n"
        self.project(with_formula(formula, global_module=old), BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        path.write_text(old.replace(" Экспорт", ""), "utf-8")
        self.rejected("ПересчитатьЧек.*нет.*модул")
        path.write_text(old.replace("()", "(Товар)"), "utf-8")
        self.rejected("L7705.*ПересчитатьЧек")
        path.write_text(old.replace("()", "(Товар = 0)"), "utf-8")
        self.build_checked({DOCUMENT, md77.GLOBAL}, formula_after=formula + ";ПредложитьСканирование()")

    def test_original_formula_can_move_to_compatible_global_export(self):
        old = "Процедура ПересчитатьЧек()\nКонецПроцедуры\n"
        data = with_formula("ПересчитатьЧек()", module=old, global_module="// общий")
        self.project(data, BROWSER, handlers=HANDLERS)
        (self.folder / "ГлобальныйМодуль.1s").write_text(old.replace("()", "() Экспорт"), "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE, md77.GLOBAL},
                           formula_after="ПересчитатьЧек();ПредложитьСканирование()")

    def test_duplicate_export_cannot_resolve_formula(self):
        compatible = "Процедура ПересчитатьЧек() Экспорт\nКонецПроцедуры\n"
        required = compatible.replace("()", "(Товар)")
        private = compatible.replace(" Экспорт", "").swapcase()
        self.project(with_formula("ПересчитатьЧек()", global_module=compatible), BROWSER)
        for code in (required + compatible, compatible + required, compatible * 2,
                     compatible + private, private + compatible,
                     "Процедура ПересчитатьЧек(Товар) Далее;\n" + compatible):
            with self.subTest(code=code):
                (self.folder / "ГлобальныйМодуль.1s").write_text(code, "utf-8")
                self.rejected("L7703.*(?i:ПересчитатьЧек)")

    def test_ambiguous_export_in_preserved_formulas(self):
        declaration = "Function Total() Export\nReturn 1;\nEndFunction\n"
        original = declaration + declaration.swapcase()
        formula = "Итог = tOtAl()"
        tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
        schema77.section(tree, "Controls")[1][form77.FORMULA] = formula
        for source, data in (
                ("preserve", with_formula(formula, column=2, global_module=original)),
                ("control", sample(tree_with_type(), module=HANDLERS, dialog=form77.serialize_dialog(tree),
                                   global_module=original))):
            with self.subTest(source=source):
                self.project(data, BROWSER)
                self.rejected("L7703.*(?i:Total)")

    def test_export_forward_and_local_precedence(self):
        procedure = "Процедура ПересчитатьЧек() Экспорт\nКонецПроцедуры\n"
        forward = "Процедура пЕРЕСЧИТАТЬчЕК() Далее;\n"
        other = "Процедура Другая(Товар) Экспорт\nКонецПроцедуры\n"
        local = "Процедура Другая()\nКонецПроцедуры\n"
        formula = "ПересчитатьЧек();Другая();Объект.Другая()"
        self.project(with_formula(formula, module=local + HANDLERS,
                                  global_module=forward + procedure + other * 2), BROWSER)
        self.build_checked({DOCUMENT}, formula_after=formula + ";ПредложитьСканирование()")

    def test_incomplete_export_cannot_resolve_retained_call(self):
        original = "Процедура ПересчитатьЧек() Экспорт\nКонецПроцедуры\n"
        self.project(with_formula("ПересчитатьЧек()", global_module=original), BROWSER)
        path = self.folder / "ГлобальныйМодуль.1s"
        for ending in ("", "КонецФункции", "КонецЕсли\nКонецПроцедуры"):
            with self.subTest(ending=ending):
                path.write_text("Процедура ПересчитатьЧек() Экспорт\n" + ending, "utf-8")
                self.rejected("ПересчитатьЧек.*глобальный модуль.*L7703")
        path.write_text(original.replace("()", "(Товар = 0)"), "utf-8")
        self.build_checked({DOCUMENT, md77.GLOBAL}, formula_after="ПересчитатьЧек();ПредложитьСканирование()")

    def test_export_structure_checked_only_for_used_global_definition(self):
        broken = "Function Total() Export\nReturn 5;\nEndProcedure"
        formula = "Сообщить(tOtAl())"
        self.project(with_formula(formula, column=2, global_module=broken), BROWSER)
        self.rejected("tOtAl.*глобальный модуль.*L7703")
        local = "Function Total()\nReturn 1;\nEndFunction\n"
        self.project(with_formula(formula, column=2, global_module=broken), BROWSER, handlers=local + HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def edit_check_formula(self, formula, *, added=False):
        data = self.src.read_bytes()
        desc = form77.describe(ert.decode_dialog(streams_of(data)[DOCUMENT]), metadata77.Metadata(data))
        if added:
            desc["controls"].append({"class": "BUTTON", "caption": "Цена", "formula": formula,
                                     "x": 15, "y": 125, "width": 50, "height": 13})
        else:
            field = next(c for c in desc["controls"] if c["id"] == 4154)
            field["formula"] = formula
        path = (self.folder / DOC_MODULE).with_suffix(".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(form77.dumps(desc), "utf-8")

    def test_new_nested_calls_must_resolve_in_final_modules(self):
        private = "Функция СкрытаяЦена()\nВозврат 5;\nКонецФункции\n"
        self.project(sample(tree_with_type(), module=HANDLERS, global_module=private), BROWSER)
        for added in (False, True):
            for name in ("СкрытаяЦена", "нетЦены", "Сумма", "ВыгрузкаЭ02"):
                with self.subTest(added=added, name=name):
                    self.edit_check_formula(f"Сообщить(ПустоеЗначение({name}()))", added=added)
                    self.rejected(f"L7704.*{name}")
        self.edit_check_formula("Сообщить(СкрытаяЦена())")
        self.rejected("4154.*L7704.*СкрытаяЦена")
        (self.folder / "ГлобальныйМодуль.1s").write_text(private.replace("()", "() Экспорт"), "utf-8")
        _, new = self.build_checked({DOCUMENT, md77.GLOBAL})
        text = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(form77.describe(text, new)["controls"][-1]["formula"], "Сообщить(СкрытаяЦена())")

    def test_new_formula_accepts_local_platform_and_qualified_calls(self):
        local = "Функция Цена()\nВозврат 1;\nКонецФункции\n"
        self.project(fixture(), *ALL, handlers=local + HANDLERS)
        formula = 'Сообщить(ПериодСтр(Цена(), Объект.Значение()), "СкрытаяЦена()")'
        self.edit_check_formula(formula, added=True)
        _, new = self.build_checked({META, DOCUMENT, CHECK_MODULE})
        text = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(form77.describe(text, new)["controls"][-1]["formula"], formula)

    def test_new_formula_global_aliases(self):
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        calls = ("CurrentDate()", "ErrorDescription()", "Question(1)", "WorkDate()",
                 "BegOfQuarter(CurDate())", "EndOfQuarter(CurrentDate())", "InputNumber(1,2,3,4)",
                 "AccPeriodStart()", "AccPeriodEnd()", "GetTAPosition()", "SystemTitle()",
                 'StrOccurrenceCount(ErrorDescription(), "а")')
        for added in (False, True):
            number = 4155 if added else 4154
            for i, call in enumerate(calls):
                with self.subTest(control=number, call=call):
                    formula = f"Сообщить({call})"
                    self.edit_check_formula(formula, added=added)
                    self.dst = self.root / f"out-{number}-{i}.MD"
                    _, new = self.build_checked({DOCUMENT, CHECK_MODULE})
                    text = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
                    controls = form77.describe(text, new)["controls"]
                    self.assertEqual([c["formula"] for c in controls if c["id"] == number], [formula])

    def test_new_formula_global_alias_errors(self):
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        for added in (False, True):
            for call, error in (("CurrentDate(1)", "L7721.*CurrentDate"), ("Question(,2)", "L7721.*Question"),
                                ("Warning(1)", "L7722.*Warning"), ("НетЦены(CurrentDate())", "L7704.*НетЦены"),
                                ("StrOccurrenceCount(ErrorDescription(), GetValue())", "L7704.*GetValue")):
                with self.subTest(added=added, call=call):
                    self.edit_check_formula(f"Сообщить({call})", added=added)
                    self.rejected(f"элемент {4155 if added else 4154}.*{error}")

    def test_new_formula_global_alias_visible_declarations(self):
        local = "Функция CurrentDate(Товар) Возврат Товар; КонецФункции\n"
        shared = ("Функция CurrentDate() Экспорт Возврат 0; КонецФункции\n"
                  "Функция Warning(Текст) Экспорт Возврат Текст; КонецФункции\n")
        self.project(sample(tree_with_type(), module=HANDLERS, global_module=shared), BROWSER,
                     handlers=local + HANDLERS)
        self.edit_check_formula("Сообщить(CurrentDate())")
        self.rejected("4154.*L7705.*CurrentDate")
        self.edit_check_formula("Сообщить(Warning(cURRENTdATE(1)))", added=True)
        self.build_checked({DOCUMENT, CHECK_MODULE})

    def test_new_nested_call_needs_a_visible_function(self):
        self.project(fixture(), *ALL, handlers=HANDLERS)
        for call, rule in (("ДобавитьЗначение(1)", "L7704"), ("ЗначениеЗаполнено(1)", "L7706"),
                           ("ПредложитьСканирование()", "L7722"), ("ПериодСтр()", "L7721")):
            with self.subTest(call=call):
                self.edit_check_formula(f"Сообщить({call})")
                self.rejected(f"4154.*{rule}.*{call.split('(')[0]}")

    def test_referenced_function_declaration_in_final_modules(self):
        self.project(sample(tree_with_type(), module=HANDLERS, global_module="// общий"), BROWSER)
        self.edit_check_formula("Сообщить(ЦенаПозиции())")
        local = self.folder / DOC_MODULE
        shared = self.folder / "ГлобальныйМодуль.1s"
        valid = "Функция ЦенаПозиции(Значение = 0) Экспорт\nВозврат 5;\nКонецФункции\n"
        for path, where in ((local, "модуль формы"), (shared, "глобальный модуль")):
            for code, error in (
                    (valid.replace("= 0", "= "), "параметр"),
                    (valid.replace("= 0", "= +"), "параметр"),
                    (valid.replace("= 0", "= 0, зНАЧЕНИЕ = 1"), "параметр"),
                    ("Функция ЦенаПозиции(Значение = ) Далее;\n" + valid, "параметр"),
                    (valid.replace("Возврат 5;", "Возврат 5 +;"), "L7718"),
                    (valid.replace("Возврат 5;", "Возврат 5 Возврат 6;"), "L7719"),
                    (valid.replace("Возврат 5;", "Возврат;"), "L7722")):
                with self.subTest(where=where, code=code):
                    path.write_text((HANDLERS if path == local else "") + code, "utf-8")
                    self.rejected(f"4154.*ЦенаПозиции.*{where}.*{error}")
            path.write_text((HANDLERS if path == local else "") + valid, "utf-8")
            self.dst = self.root / (path.stem + ".MD")
            self.build_checked({DOCUMENT, CHECK_MODULE if path == local else md77.GLOBAL})
            if path == local:
                local.write_text(HANDLERS, "utf-8")
                self.dst = self.root / "out.MD"

    def test_referenced_function_scope_and_required_parameters(self):
        bad = "Function Price(Val Product, Mode = ) Export\nReturn 1;\nEndFunction\n"
        good = "Function Price(Val Product, Mode = -1)\nReturn Product;\nEndFunction\n"
        unused = bad.replace("Price", "Other").replace("Return 1;", "Return;")
        self.project(sample(tree_with_type(), module=HANDLERS, global_module=bad), BROWSER,
                     handlers=HANDLERS + unused + good)
        self.edit_check_formula("Сообщить(pRICE(1))", added=True)
        self.build_checked({DOCUMENT, CHECK_MODULE})
        self.dst = self.root / "export.MD"
        (self.folder / DOC_MODULE).write_text(HANDLERS + unused, "utf-8")
        self.rejected("(?i:price).*глобальный модуль.*параметр")
        exported = good.replace(")\n", ") Export\n")
        (self.folder / "ГлобальныйМодуль.1s").write_text(unused + exported, "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE, md77.GLOBAL})

    def test_retained_calls_check_referenced_declarations(self):
        code = "Процедура Пересчитать(Товар, Режим = 1)\nВозврат 5;\nКонецПроцедуры\n"
        self.project(with_formula("Пересчитать(1)", module=HANDLERS + code), BROWSER)
        self.rejected("Количество.*Пересчитать.*модуль формы.*L7722")
        bad = "Function Price(Val Product, Mode = ) Export\nReturn 5;\nEndFunction\n"
        self.project(with_computed_column("Price(1)", global_module=bad), BROWSER)
        self.rejected("Цена.*Price.*глобальный модуль.*параметр")

    def test_referenced_function_cannot_be_shadowed_by_module_variable(self):
        valid = "Функция ЦенаПозиции() Экспорт\nВозврат 5;\nКонецФункции\n"
        variable = "Перем ЦЕНАПОЗИЦИИ;\n"
        for local, shared in ((variable + valid, ""), (variable, valid), ("", variable + valid)):
            with self.subTest(local=local, shared=shared):
                self.project(sample(tree_with_type(), module=local + HANDLERS, global_module=shared), BROWSER)
                self.edit_check_formula("Сообщить(ЦенаПозиции())")
                self.rejected("4154.*ЦенаПозиции.*переменной")
        # A variable inside another procedure does not hide the exported function.
        other = f"Процедура Другая()\n{variable}КонецПроцедуры\n"
        self.project(sample(tree_with_type(), module=other + HANDLERS, global_module=valid), BROWSER)
        self.build_checked({DOCUMENT})

    def test_control_name_conflicts_with_referenced_local_handler(self):
        function = "Функция ВыбДатаНач()\nВозврат 5;\nКонецФункции\n"
        self.project(fixture(), BROWSER, handlers=HANDLERS + function)
        self.edit_check_formula("Сообщить(ВыбДатаНач())")
        self.rejected("4154.*ВыбДатаНач.*контекст")
        path = (self.folder / DOC_MODULE).with_suffix(".json")
        desc = json.loads(path.read_text("utf-8"))
        field = next(c for c in desc["controls"] if c["id"] == 4154)
        self.assertEqual(field["identifier"], "выбДатаНач")
        field["identifier"] = "ДругаяДата"
        path.write_text(form77.dumps(desc), "utf-8")
        _, new = self.build_checked({DOCUMENT, CHECK_MODULE})
        dialog = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(form77.describe(dialog, new)["controls"], desc["controls"])

    def test_retained_formulas_check_additional_handler_names(self):
        function = "Функция ВыбДатаНач()\nВозврат 5;\nКонецФункции\n"
        for column, source in (("Количество", with_formula("Сообщить(ВЫБдатаНАЧ())", module=function + HANDLERS)),
                               ("Цена", with_computed_column("выбДатаНач()", module=function + HANDLERS))):
            with self.subTest(column=column):
                self.project(source, BROWSER)
                self.rejected(f"{column}.*(?i:выбдатанач).*контекст")
        self.project(with_formula("Сообщить(Объект.ВыбДатаНач())", module=function + HANDLERS), BROWSER)
        self.build_checked({DOCUMENT}, formula_after="Сообщить(Объект.ВыбДатаНач());ПредложитьСканирование()")

    def test_control_formula_parse_errors_before_call_resolution(self):
        self.project(sample(tree_with_type(), module=HANDLERS), BROWSER)
        for formula, rule in (("ПредложитьСканирование(()", "L7702"),
                              ("Сообщить(ПериодСтр(1,2)", "L7702"),
                              ('Сообщить("строка)', "L7701")):
            with self.subTest(formula=formula):
                self.edit_check_formula(formula)
                self.rejected(f"4154.*{rule}")
        self.edit_check_formula("ПредложитьСканирование()")
        self.build_checked({DOCUMENT})

    def test_parse_errors_in_retained_control_and_columns(self):
        formula = "Сообщить(ПериодСтр(1,2)"
        tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
        schema77.section(tree, "Controls")[3][form77.FORMULA] = formula
        for location, data in (
                ("4154", sample(tree_with_type(), module=HANDLERS, dialog=form77.serialize_dialog(tree))),
                ("МаркаBase64", with_formula(formula, column=2)),
                ("Количество", with_formula(formula))):
            with self.subTest(location=location):
                self.project(data, BROWSER)
                self.rejected(f"{location}.*L7702")

    def test_removed_function_rechecks_builtin_signature(self):
        for name, formula, column, rule in (
                ("ПериодСтр", "ПериодСтр()", 1, "L7721"),
                ("Сообщить", "Итог = Сообщить()", 1, "L7722"),
                ("pERIODsTR", "Сообщить(PeriodStr())", 2, "L7721"),
                ("Message", "Итог = mESSAGE()", 2, "L7722")):
            with self.subTest(formula=formula, column=column):
                old = f"Функция {name}()\nВозврат 1;\nКонецФункции\n"
                self.project(with_formula(formula, module=old, column=column), BROWSER, handlers=HANDLERS)
                self.rejected(f"{rule}.*(?i:{name})")

    def test_removed_export_rechecks_builtin_in_control(self):
        old = "Функция Сообщить() Экспорт\nВозврат 1;\nКонецФункции\n"
        tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
        schema77.section(tree, "Controls")[1][form77.FORMULA] = "Итог = Сообщить()"
        self.project(sample(tree_with_type(), module=HANDLERS, dialog=form77.serialize_dialog(tree),
                            global_module=old), BROWSER)
        (self.folder / "ГлобальныйМодуль.1s").write_text(old.replace(" Экспорт", ""), "utf-8")
        self.rejected("L7722.*Сообщить")

    def test_builtin_in_retained_formula_without_module_edit(self):
        for formula, column, message in (("ПериодСтр()", 1, "L7721.*ПериодСтр"),
                                         ("Итог = Сообщить()", 2, "L7722.*Сообщить")):
            with self.subTest(formula=formula):
                self.project(with_formula(formula, column=column), BROWSER)
                self.rejected(message)

    def test_compatible_builtin_after_removing_function(self):
        old = ("Функция Сообщить()\nВозврат 1;\nКонецФункции\n"
               "Функция ПериодСтр(Начало, Конец)\nВозврат 1;\nКонецФункции\n")
        formula = "Сообщить();Текст = ПериодСтр(1, 2);Итог = Объект.Сообщить()"
        self.project(with_formula(formula, module=old), BROWSER, handlers=HANDLERS)
        self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after=formula + ";ПредложитьСканирование()")

    def test_local_and_export_take_precedence_over_builtin(self):
        function = "Функция Сообщить()\nВозврат 1;\nКонецФункции\n"
        formula = "Итог = Сообщить()"
        for i, (local, exported) in enumerate((
                (function, "Процедура Сообщить(Текст) Экспорт\nКонецПроцедуры\n"),
                ("", function.replace("()", "() Экспорт")))):
            with self.subTest(local=bool(local)):
                self.dst = self.root / f"resolved{i}.MD"
                self.project(with_formula(formula, module=function, global_module=exported),
                             BROWSER, handlers=local + HANDLERS)
                self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after=formula + ";ПредложитьСканирование()")

    def test_calls_in_controls_and_module_use_final_signatures(self):
        call = "ПредложитьСканирование(1)"
        old = HANDLERS.replace("Сканирование()", "Сканирование(Режим = 0)")
        caller = f"Процедура Проверить()\n    {call};\nКонецПроцедуры\n"
        self.project(sample(tree_with_type(), module=old + caller), BROWSER, handlers=HANDLERS + caller)
        self.rejected("L7705.*ПредложитьСканирование")
        tree = ert.parse_dialog(ert.decode_dialog(streams_of(fixture())[DOCUMENT]))
        schema77.section(tree, "Controls")[1][form77.FORMULA] = call
        data = sample(tree_with_type(), module=old, dialog=form77.serialize_dialog(tree))
        self.project(data, BROWSER, handlers=HANDLERS)
        self.rejected("L7705.*ПредложитьСканирование")

    def test_formula_uses_executable_calls_only(self):
        call = "ПредложитьСканирование()"
        for i, (original, expected) in enumerate((
                ("НеПредложитьСканирование ( )", "НеПредложитьСканирование ( );" + call),
                ("Объект.ПредложитьСканирование()", "Объект.ПредложитьСканирование();" + call),
                ('Сообщить("ПредложитьСканирование() //")', 'Сообщить("ПредложитьСканирование() //");' + call),
                ("Сумма(); // пересчёт", "Сумма();" + call + " // пересчёт"),
                ("Сумма() // " + call, "Сумма();" + call + " // " + call),
                ("// " + call, call + " // " + call),
                ("// " + call + "\r\n Сумма()", "// " + call + "\r\n Сумма();" + call),
                ("", call))):
            with self.subTest(original=original):
                self.dst = self.root / f"formula{i}.MD"
                self.project(with_formula(original), BROWSER)
                plan, _ = self.build_checked({DOCUMENT}, formula_after=expected)
                parsed = lint77.parse(lint77.Source("формула", "Количество", plan[BROWSER]["formula_after"]))
                self.assertFalse(parsed.diagnostics)
                calls = [j for j, token in enumerate(parsed.tokens) if token.key == "предложитьсканирование"
                         and lint77.is_unqualified_call(parsed, j)]
                self.assertEqual(calls, [len(parsed.tokens) - 3])
                self.assertIn(calls[0], parsed.standalone_calls)

    def test_duplicate_or_incomplete_formula_is_rejected(self):
        for original, message in (("Сумма(); пРеДложитьСканирование ( ) // вызов", "уже присутствует"),
                                  ("Сумма(", "формул"), ('Сообщить("строка)', "формул")):
            with self.subTest(original=original):
                self.project(with_formula(original), BROWSER)
                self.rejected(message)

    def test_generated_formula_requires_an_executable_standalone_call(self):
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        for prefix in ("Сумма() // ", "Сумма();Объект.", "Сумма();Результат = "):
            text = prefix + "ПредложитьСканирование()"
            with self.subTest(text=text), patch.object(schema77, "_append_call", return_value=text):
                self.rejected("формулы Browser.*ПредложитьСканирование")

    def test_other_computed_column_is_kept_in_place(self):
        data = with_computed_column("ЦенаТовара()")
        self.project(data, BROWSER)
        self.build_checked({DOCUMENT})
        self.assertEqual(columns(streams_of(self.dst.read_bytes())[DOCUMENT])[-1], columns(streams_of(data)[DOCUMENT])[-1])

    def second_browser(self):
        self.prepare_demo()
        first = self.root / "first.MD"
        md77.build(self.src, self.folder, first)
        self.src, self.folder = self.root / "in.MD", self.root / "second"
        extra = ("Функция ПолучитьЦену()\nВозврат 5;\nКонецФункции\n"
                 "Процедура ОбновитьЦену()\nКонецПроцедуры\n")
        spec = self.project(first.read_bytes(), BROWSER, handlers=HANDLERS + extra)
        spec[BROWSER].update(name="ЦенаПозиции", caption="Цена позиции",
                             function="ПолучитьЦену", procedure="ОбновитьЦену")
        self.save(spec)
        return extra

    def test_second_browser_keeps_first_function(self):
        extra = self.second_browser()
        path = self.folder / DOC_MODULE
        wrong = ("Процедура ПолучитьСтатусПроверкиМарки()\nКонецПроцедуры\n"
                 "Процедура ПредложитьСканирование()\nКонецПроцедуры\n")
        path.write_text(wrong + extra, "utf-8")
        self.rejected("СтатусМарки.*L7722.*ПолучитьСтатусПроверкиМарки")
        path.write_text(HANDLERS + extra, "utf-8")
        plan, _ = self.build_checked({DOCUMENT, CHECK_MODULE},
                                     formula_after="Сумма();ПредложитьСканирование();ОбновитьЦену()")
        self.assertEqual(plan[BROWSER]["id"], 4155)
        self.assertFalse(plan["requires_reorganization"])
        after = columns(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(after[2][4:9], ["4154", "", "ПолучитьСтатусПроверкиМарки()", "СтатусМарки", "0"])
        self.assertEqual(after[3][7:9], ["МаркаBase64", "241"])

    def test_second_browser_rechecks_calls_in_retained_handlers(self):
        extra = self.second_browser()
        path = self.folder / DOC_MODULE
        path.write_text(handlers_returning("ПредложитьСканирование()") + extra, "utf-8")
        self.rejected("СтатусМарки.*ПолучитьСтатусПроверкиМарки.*L7722.*ПредложитьСканирование")
        bad = HANDLERS.replace("КонецПроцедуры", "ПериодСтр(); КонецПроцедуры")
        path.write_text(bad + extra, "utf-8")
        self.rejected("Количество.*ПредложитьСканирование.*L7721.*ПериодСтр")
        path.write_text(HANDLERS + extra, "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after="Сумма();ПредложитьСканирование();ОбновитьЦену()")

    def test_second_browser_protects_first_column_name(self):
        extra = self.second_browser()
        path = self.folder / DOC_MODULE
        for code, kind in (("Перем СТАТУСМАРКИ;", "переменной"),
                           ("Процедура сТАТУСмАРКИ()\nКонецПроцедуры", "подпрограммой")):
            with self.subTest(kind=kind):
                path.write_text(code + "\n" + HANDLERS + extra, "utf-8")
                self.rejected(f"колонки СтатусМарки.*{kind}.*модуля")
        path.write_text(HANDLERS + extra, "utf-8")
        data = self.src.read_bytes()
        desc = form77.describe(ert.decode_dialog(streams_of(data)[DOCUMENT]), metadata77.Metadata(data))
        field = next(c for c in desc["controls"] if c["id"] == 4154)
        field["identifier"] = "СТАТУСМАРКИ"
        path.with_suffix(".json").write_text(form77.dumps(desc), "utf-8")
        self.rejected("колонки СтатусМарки.*элементом формы")
        field["identifier"] = "ДругаяДата"
        path.with_suffix(".json").write_text(form77.dumps(desc), "utf-8")
        path.write_text(HANDLERS + extra + "Процедура Проба(СтатусМарки)\nКонецПроцедуры", "utf-8")
        self.build_checked({DOCUMENT, CHECK_MODULE}, formula_after="Сумма();ПредложитьСканирование();ОбновитьЦену()")

    def test_computed_column_requires_value_from_visible_call(self):
        exported = "Процедура ЦенаТовара() Экспорт\nКонецПроцедуры\n"
        for formula, name in (("цЕНАтОВАРА() // цена", "цЕНАтОВАРА"), ("Сообщить()", "Сообщить")):
            with self.subTest(formula=formula):
                self.project(with_computed_column(formula, global_module=exported), BROWSER)
                self.rejected(f"Цена.*L7722.*{name}")
        local = "Функция ЦенаТовара()\nВозврат 5;\nКонецФункции\n"
        self.project(with_computed_column("цЕНАтОВАРА()", global_module=exported, module=local + HANDLERS), BROWSER)
        self.build_checked({DOCUMENT})

    def test_browser_with_ordinary_edit_of_same_form(self):
        data = fixture()
        self.project(data, BROWSER, handlers=HANDLERS)
        desc = form77.describe(ert.decode_dialog(streams_of(data)[DOCUMENT]), metadata77.Metadata(data))
        desc["form"]["caption"] = "Учебный чек"
        (self.folder / DOC_MODULE).with_suffix(".json").write_text(form77.dumps(desc), "utf-8")
        _, new = self.build_checked({DOCUMENT, CHECK_MODULE})
        dialog = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        self.assertEqual(form77.describe(dialog, new)["form"]["caption"], "Учебный чек")

    def test_browser_uses_final_control_names_after_rename(self):
        data = fixture()
        spec = self.project(data, BROWSER, handlers=HANDLERS)
        desc = form77.describe(ert.decode_dialog(streams_of(data)[DOCUMENT]), metadata77.Metadata(data))
        field = next(c for c in desc["controls"] if c["identifier"] == "выбДатаНач")
        field["identifier"] = "НачальнаяДата"
        (self.folder / DOC_MODULE).with_suffix(".json").write_text(form77.dumps(desc), "utf-8")
        spec[BROWSER]["name"] = "начальнаяДата"
        self.save(spec)
        self.rejected("имя колонки занято элементом формы")
        spec[BROWSER]["name"] = "ВыбДатаНач"
        self.save(spec)
        plan, new = self.build_checked({DOCUMENT, CHECK_MODULE})
        self.assertEqual(plan[BROWSER]["name"], "ВыбДатаНач")
        dialog = ert.decode_dialog(streams_of(self.dst.read_bytes())[DOCUMENT])
        controls = form77.describe(dialog, new)["controls"]
        self.assertEqual(controls, desc["controls"])

    def test_repeat_even_after_rebinding(self):
        cases = ((ENUM, fixture(), {META}, "перечисление уже существует"),
                 (ATTR, sample(tree_with_type()), {META}, "имя реквизита уже занято"),
                 (BROWSER, fixture(), {DOCUMENT, CHECK_MODULE}, "колонка уже существует"))
        for operation, data, streams, message in cases:
            with self.subTest(operation=operation):
                self.dst = self.root / (operation + ".MD")
                spec = self.project(data, operation, handlers=HANDLERS if operation == BROWSER else None)
                self.build_checked(streams)
                self.src.write_bytes(self.dst.read_bytes())
                self.dst = self.root / "repeat.MD"
                self.rejected("SHA-256")
                spec["template_sha256"] = sha256(self.src.read_bytes()).hexdigest()
                self.save(spec)
                self.rejected(message)

    def test_unrelated_metadata_edit_in_browser_build_is_rejected(self):
        self.project(fixture(), BROWSER, handlers=HANDLERS)
        rebuild = ert.CompoundFile.rebuild

        def corrupt(compound, replacements):
            entry = compound.find_stream(metadata77.STREAM)
            self.assertNotIn(entry.entry_id, replacements)
            damaged = compound.read_stream(entry).replace(b"1234", b"1235")
            return rebuild(compound, replacements | {entry.entry_id: damaged})

        with patch.object(ert.CompoundFile, "rebuild", corrupt):
            self.rejected("посторонний поток.*Main MetaData Stream")

    def test_existing_destination_is_untouched(self):
        self.project(fixture(), ENUM)
        self.dst.write_bytes(b"existing output")
        before = snapshot(self.root)
        with patch.object(md77, "_publish") as publish:
            with self.assertRaisesRegex(ert.ErtError, "Выход уже существует"):
                md77.build(self.src, self.folder, self.dst)
            publish.assert_not_called()
        self.assertEqual(snapshot(self.root), before)
