"""Creation of a drop-down list in an ERT template (task 107)."""
import unittest

from harness77 import ert_module as ert, form77
from harness77.metadata77 import Attribute
from test_form77 import DIALOG, MODULE, records, tall


COMBO = {"class": "COMBOBOX", "identifier": "Список77", "formula": "ВыгрузкаЭ02()",
         "x": 10, "y": 170, "width": 100, "height": 60}


class ComboTests(unittest.TestCase):
    def description(self, **changes):
        d = tall(dict(COMBO, **changes))
        d["form"]["height"] = 240
        return d

    def test_new_list_round_trip_and_binding(self):
        text, changes = form77.apply(DIALOG, self.description(), MODULE)
        record = records(text)[-1]
        self.assertEqual((record[1], record[2], record[14], record[19]),
                         ("COMBOBOX", "1352663107", "U", "16777216"))
        self.assertEqual((record[11], record[12], record[6]), ("ВыгрузкаЭ02()", "Список77", "60"))
        self.assertEqual(changes[-1], {"control": 4155, "added": "COMBOBOX"})
        self.assertIn("список77", form77.dialog_identifiers(form77.describe(text)))
        self.assertEqual(form77.apply(text, form77.describe(text), MODULE), (text, []))
        # The template's original records remain literal, including unknown properties.
        self.assertEqual(records(text)[:-1], records(DIALOG))

    def test_explicit_undefined_and_optional_handler(self):
        text, _ = form77.apply(DIALOG, self.description(type={"kind": "undefined"}, formula=""), MODULE)
        self.assertEqual(records(text)[-1][11], "")

    def test_refusals(self):
        for changes, message in [
            ({"identifier": ""}, "нет свойств identifier"),
            ({"type": {"kind": "string"}}, "не подходит"),
            ({"type": {"kind": "undefined", "length": 1}}, "без длины"),
            ({"formula": "НетПроцедуры()"}, "которого нет"),
            ({"formula": "Список77 + 1"}, "должна быть вызовом"),
            ({"identifier": "выбДатаНач"}, "уже есть"),
            ({"y": 235}, "клиентскую область"),
            ({"y": 140}, "накладывается"),
        ]:
            with self.subTest(changes=changes), self.assertRaisesRegex(ert.ErtError, message):
                form77.apply(DIALOG, self.description(**changes), MODULE)
        with self.assertRaisesRegex(ert.ErtError, "переменной Перем"):
            form77.apply(DIALOG, self.description(), "Перем Список77;\n" + MODULE)

    def test_lists_and_table_in_configuration_forms(self):
        for kind in ("COMBOBOX", "LISTBOX", "TABLE"):
            with self.subTest(kind=kind):
                description = self.description(**{"class": kind, "type": {"kind": "undefined"}})
                text, _ = form77.apply(DIALOG, description, MODULE, context=form77.FormContext())
                control = form77.describe(text)["controls"][-1]
                self.assertEqual((control["class"], control["identifier"], control["formula"]),
                                 (kind, "Список77", "ВыгрузкаЭ02()"))
                self.assertEqual(records(text)[:-1], records(DIALOG))
                self.assertEqual(form77.apply(text, form77.describe(text), MODULE), (text, []))

    def test_radio_group_preserves_option_order_and_binding(self):
        group = {"class": "RADIO", "identifier": "Режим77", "options": ["Первый", "Второй", "Третий"],
                 "x": 10, "y": 170, "width": 75, "height": 12, "formula": "ВыгрузкаЭ02()"}
        second = dict(group, identifier="Вид77", x=95)
        description = form77.loads(form77.dumps(tall(group, second)).encode())
        text, changes = form77.apply(DIALOG, description, MODULE)
        self.assertEqual([c["control"] for c in changes if c.get("added") == "RADIO"], list(range(4155, 4161)))
        first = records(text)[-6:-3]
        self.assertEqual([(r[0], r[4], r[12], r[2]) for r in first],
                         [("Третий", "194", "", "1342177289"), ("Второй", "182", "", "1342177289"),
                          ("Первый", "170", "Режим77", "1342308361")])
        self.assertEqual(first[-1][11], "ВыгрузкаЭ02()")
        self.assertEqual(records(text)[-1][12], "Вид77")
        self.assertEqual(form77.apply(text, form77.describe(text), MODULE), (text, []))
        for edit, message in [({"options": []}, "список подписей"), ({"options": "АБ"}, "список подписей"),
                              ({"identifier": ""}, "identifier"), ({"id": 4155}, "ID"),
                              ({"height": 50}, "клиентскую область")]:
            with self.subTest(edit=edit), self.assertRaisesRegex(ert.ErtError, message):
                description = form77.loads(form77.dumps(tall(dict(group, **edit))).encode())
                form77.apply(DIALOG, description, MODULE)

    def test_radio_can_bind_to_a_numeric_document_attribute(self):
        group = {"class": "RADIO", "identifier": "Режим77", "options": ["А", "Б"], "x": 10, "y": 170,
                 "width": 80, "height": 12, "type": {"kind": "number", "length": 1}}
        attribute = Attribute("Режим77", "N", None, length=1)
        context = form77.FormContext(owner="Документ.Тест", attributes={"режим77": attribute})
        text, changes = form77.apply(DIALOG, tall(group), MODULE, context=context)
        self.assertEqual(changes[-1]["attribute"], "Документ.Тест.Режим77")
        self.assertEqual(records(text)[-1][14:17], ["N", "1", "0"])
        with self.assertRaisesRegex(ert.ErtError, "должно иметь тип реквизита"):
            form77.apply(DIALOG, tall(dict(group, type={"kind": "number", "length": 3})), MODULE, context=context)
        with self.assertRaisesRegex(ert.ErtError, "недостаточна"):
            form77.apply(DIALOG, tall(dict(group, options=list("АБВГДЕЖЗИК"))), MODULE, context=context)


if __name__ == "__main__":
    unittest.main()
