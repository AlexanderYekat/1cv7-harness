import re
import struct
import tomllib
import unittest

from prepare import HERE, hide_template_controls, layout, native_project, status_bitmap


class AdvancedFormLayoutTest(unittest.TestCase):
    def test_added_controls_fit_and_bind_existing_module_procedures(self):
        for example, required in (("order-tree", {"Заказ77"}), ("product-picker", {"Товары77", "Корзина77"})):
            with self.subTest(example=example):
                original = {"class": "BUTTON", "id": 7, "x": 8, "y": 20, "width": 32, "height": 12,
                            "caption": "Шаблон", "formula": "Шаблон()"}
                dialog = layout({"form": {"width": 190, "height": 90}, "controls": [original]}, example)
                source = (HERE / (example + ".1s")).read_text(encoding="utf-8")
                frame = dialog["form"]
                controls = dialog["controls"]
                self.assertEqual({row["identifier"] for row in controls[1:] if "identifier" in row}, required)
                self.assertEqual(controls[0]["id"], 7)
                self.assertEqual(controls[0]["formula"], "ДействиеШаблона()")
                hidden = hide_template_controls(source, controls[:1])
                self.assertIn("Форма.Шаблон77Элемент7.Видимость(0);", hidden)
                self.assertNotIn("@TEMPLATE_VISIBILITY@", hidden)
                for row in controls:
                    self.assertGreaterEqual(row["x"], 4)
                    self.assertGreaterEqual(row["y"], 15)
                    self.assertLessEqual(row["x"] + row["width"], frame["width"] - 3)
                    self.assertLessEqual(row["y"] + row["height"], frame["height"] - 3)
                    if "formula" in row:
                        routine = row["formula"].removesuffix("()")
                        self.assertRegex(source, rf"Процедура {re.escape(routine)}\(")

    def test_bitmap_is_two_16_pixel_icons_with_transparent_color(self):
        data = status_bitmap()
        self.assertEqual(struct.unpack("<2sIHHI", data[:14]), (b"BM", len(data), 0, 0, 54))
        self.assertEqual(struct.unpack_from("<iiHH", data, 18), (32, 16, 1, 24))
        colors = {tuple(data[index:index + 3]) for index in range(54, len(data), 3)}
        self.assertEqual(colors, {(128, 128, 0), (70, 140, 25), (25, 32, 190)})

    def test_picker_events_use_the_1cpp_form_handler_names(self):
        source = (HERE / "product-picker.1s").read_text(encoding="utf-8")
        for control, events in (
            ("Товары77", ("ПриВыводеСтроки", "НачалоПеретаскивания", "ОкончаниеПеретаскивания")),
            ("Корзина77", ("ПриВыводеСтроки", "ПроверкаПеретаскивания", "Перетаскивание")),
        ):
            for event in events:
                self.assertIn(f"Процедура {control}{event}(ТабличноеПоле,", source)

    def test_profiles_sequence_actions_before_reading_expected_results(self):
        for name, actions in (
            ("order-tree", ["Раскрыть", "Свернуть", "Проверить"]),
            ("product-picker", ["Показать остатки", "Добавить выбранный", "Добавить выбранный", "Проверить"]),
        ):
            project = tomllib.loads(native_project(name))
            self.assertEqual(project["build"]["source"], name + ".1s")
            self.assertEqual(project["build"]["form"], name + ".form.json")
            self.assertEqual(project["deadlines"]["open_timeout_s"], 420)
            self.assertEqual(project["deadlines"]["cancel_timeout_s"], 15)
            self.assertEqual([test["command"] for test in project["platform"]["tests"]], ["open", "result"])
            steps = project["platform"]["parameters"]["steps"]
            self.assertEqual(steps[:-1], [{"click": action} for action in actions])
            self.assertIn("message", steps[-1])


if __name__ == "__main__":
    unittest.main()
