"""Verify the 1C++ factory and the named STATIC survive form rebuild."""

import unittest

from harness77 import form77
from harness77.ert_module import ErtError
from test_ert_dialog import DIALOG


HOST = {"class": "STATIC", "caption": "HTML", "identifier": "Панель77",
        "x": 10, "y": 20, "width": 200, "height": 100}
BINDING = {"progid": "Shell.Explorer.2", "factory": "СоздатьПанель77"}
MODULE = ("Перем Контейнер;\r\n\r\n"
          "Процедура ПослеОткрытия()\r\n"
          "    Контейнер = СоздатьПанель77();\r\n"
          "КонецПроцедуры\r\n\r\n"
          "Процедура Панель77_DocumentComplete(Диспетчер, Адрес)\r\n"
          "КонецПроцедуры\r\n")


class FormActiveXTests(unittest.TestCase):
    def description(self, host):
        description = form77.describe(DIALOG)
        description["controls"].append(host)
        return description

    def test_factory_is_added_without_changing_the_dialog_record_or_events(self):
        plain = form77.rebuild(DIALOG, self.description(HOST), MODULE)
        description = self.description(dict(HOST, activex=BINDING))
        description = form77.loads(form77.dumps(description).encode("utf-8"))
        result = form77.rebuild(DIALOG, description, MODULE)
        self.assertEqual(result.text, plain.text)
        self.assertEqual(result.changes[-1], {"control": 4155, "property": "activex", "to": BINDING})
        self.assertTrue(result.module_text.startswith("Перем Контейнер;"))
        self.assertIn('УстановитьАтрибут(Форма, "Панель77")', result.module_text)
        self.assertIn('СозданныйОбъект = Контейнер.СоздатьЭУ("Shell.Explorer.2")', result.module_text)
        self.assertIn("ОбработкаСобытий = 1", result.module_text)
        self.assertIn(MODULE.split("\r\n\r\n", 1)[1], result.module_text)
        self.assertLess(result.module_text.index("Функция СоздатьПанель77()"),
                        result.module_text.index("Процедура ПослеОткрытия()"))

    def test_ambiguous_and_invalid_bindings_fail_before_module_generation(self):
        for changes in ({"identifier": ""}, {"class": "BUTTON"},
                        {"activex": {"progid": '""; КонецФункции', "factory": "Фабрика"}},
                        {"activex": {"progid": "Shell.Explorer.2", "factory": "ПослеОткрытия"}},
                        {"activex": {"progid": "Shell.Explorer.2", "factory": "Панель77"}}):
            host = dict(HOST, activex=BINDING)
            host.update(changes)
            with self.subTest(changes=changes), self.assertRaises(ErtError):
                form77.rebuild(DIALOG, self.description(host), MODULE)
        with self.assertRaisesRegex(ErtError, "неизвестные свойства"):
            description = self.description(dict(HOST, activex=BINDING))
            form77.loads(form77.dumps(dict(description, schema_version=2)).encode("utf-8"))
