import json
from pathlib import Path
import tempfile
import unittest

from harness77 import form_menu77 as menu


SOURCE = '''Перем Действия;
Процедура Печать()
    Меню = СоздатьОбъект("СписокЗначений");
    Меню.ДобавитьЗначение(1, "М-2");
    Меню.ДобавитьЗначение(2, "М-2а");
    Меню.ВыбратьЗначение(Режим,,,,1);
КонецПроцедуры
Действия = СоздатьОбъект("СписокЗначений");
Действия.ДобавитьЗначение("Отчет");
'''


class SourceMenuTests(unittest.TestCase):
    def test_edit_order_titles_and_values_without_touching_dispatch_or_other_scope(self):
        original = SOURCE.replace("\n", "\r\n")
        items = [{"value": 2, "caption": 'Копия "М-2а"'}, {"value": 3, "caption": "Новая"}]
        result = menu.replace_items(original, "меню", "ПЕЧАТЬ", items)
        expected = original.replace('1, "М-2"', '2, "Копия ""М-2а"""').replace('2, "М-2а"', '3, "Новая"')
        self.assertEqual(result, expected)
        self.assertEqual(menu._initializer(result, "Меню", "Печать").items, items)

    def test_module_scope_keeps_action_key_separate_from_title(self):
        result = menu.replace_items(SOURCE, "Действия", None, [{"value": "Отчет", "caption": "Движения"}])
        self.assertTrue(result.endswith('Действия.ДобавитьЗначение("Отчет", "Движения");\n'))
        self.assertEqual(menu.replace_items(SOURCE, "Действия", None, [{"value": "Отчет"}]), SOURCE)
        with self.assertRaises(ValueError):
            menu.replace_items(SOURCE, "Меню", None, [])

    def test_empty_list_round_trip_without_final_newline(self):
        source = SOURCE.rstrip()
        empty = menu.replace_items(source, "Действия", None, [])
        self.assertTrue(empty.endswith('Действия = СоздатьОбъект("СписокЗначений");'))
        self.assertEqual(menu.replace_items(empty, "Действия", None, [{"value": "Отчет"}]), source)

    def test_keeps_comments_and_refuses_dynamic_or_ambiguous_blocks(self):
        call = '    Меню.ДобавитьЗначение(1, "М-2");'
        for alternative in (call + " // примечание", "// первый пункт\n" + call,
                            call.replace("1,", "Номер,"), "Если Флаг Тогда\n" + call + "\nКонецЕсли;",
                            'Меню = СоздатьОбъект("СписокЗначений");\n' + call):
            with self.subTest(alternative=alternative), self.assertRaises(ValueError):
                menu.replace_items(SOURCE.replace(call, alternative), "Меню", "Печать", [])

    def test_refuses_unrepresentable_data(self):
        for items in ({}, [{"title": "x"}], [{"value": True}], [{"value": 1, "caption": 7}],
                      [{"value": -1}], [{"value": "a\nb"}], [{"value": "😀"}]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                menu.replace_items(SOURCE, "Меню", "Печать", items)

    def test_file_cli_preserves_bom_and_does_not_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, spec, output = (root / f for f in ("form.1s", "items.json", "new.1s"))
            source.write_bytes(SOURCE.encode("utf-8-sig"))
            spec.write_text(json.dumps([{"value": 2}]), encoding="utf-8")
            args = [str(source), "--list", "Меню", "--procedure", "Печать", "--items", str(spec), "--output", str(output)]
            self.assertEqual(menu.main(args), 0)
            self.assertEqual(menu.main(args), 2)
            self.assertTrue(output.read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertEqual(source.read_bytes(), SOURCE.encode("utf-8-sig"))
