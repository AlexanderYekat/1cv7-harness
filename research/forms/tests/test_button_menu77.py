from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import button_menu77 as menu
import scenario77


def entry(text, **changes):
    return {"text": text, "enabled": True, "separator": False, "submenu": False, "highlighted": False, **changes}


class ButtonMenuTests(unittest.TestCase):
    def test_button_resolution_and_modal_action(self):
        desc = {"controls": [{"id": 1, "class": "BUTTON", "caption": "&Действия..."}]}
        steps = scenario77.steps({"steps": [{"menu": "Действия...", "item": "Отчет"}, {"dialog": "Продолжить?"}]})
        self.assertEqual(scenario77.resolve(steps, desc)[0]["record_id"], 1)
        self.assertEqual(steps[1]["chain"], 1)
        with self.assertRaises(ValueError):
            scenario77.resolve(steps, {"controls": [dict(desc["controls"][0], **{"class": "COMBOBOX"})]})

    def test_literal_order_and_unique_enabled_command(self):
        items = [entry("А"), entry("", separator=True), entry("Б")]
        self.assertEqual(menu.select_index(items, {"items": ["А", "Б"], "item": "Б"}), 2)
        self.assertIsNone(menu.select_index(items, {}))
        for listing, step in ((items, {"items": ["Б", "А"]}), (items, {"item": "б"}),
                              (items * 2, {"item": "А"}), ([entry("А", enabled=False)], {"item": "А"}),
                              ([entry("А", submenu=True)], {"item": "А"})):
            with self.subTest(step=step), self.assertRaises(ValueError):
                menu.select_index(listing, step)

    def test_rejects_missing_title_and_unfinished_preview(self):
        for steps in ([{"menu": "Печать", "item": ""}], [{"menu": "Печать", "opens": "Таблица"}],
                      [{"menu": "Печать", "item": "М-2", "opens": "Таблица"}, {"menu": "Действия"}]):
            with self.assertRaises(ValueError):
                scenario77.steps({"steps": steps})
        step = scenario77.steps({"steps": [{"menu": "Печать", "item": "М-2", "opens": "Таблица"}]})[0]
        self.assertIn("did not open", scenario77.judge(step, {"action": {"menu_closed": True}}, [], True))

    def test_changed_menu_aborts_navigation_before_enter(self):
        items = [entry("А"), entry("Б")]
        with patch.object(menu, "entries", side_effect=[items, [entry("Б"), entry("А")]]), patch.object(menu, "press") as press:
            with self.assertRaisesRegex(RuntimeError, "changed"):
                menu.highlight(Mock(), 1, 2, items, 1, threading.Event(), time.monotonic() + 2)
        self.assertEqual([c.args[-1] for c in press.call_args_list], ["down"])

    def test_mismatch_dismisses_only_the_open_popup(self):
        form, record = Mock(), {}
        with patch.object(menu, "popup_window", return_value=4), patch.object(menu, "menu_handle", return_value=5), \
                patch.object(menu, "entries", return_value=[entry("А")]), patch.object(menu, "press") as press:
            menu.handle(form, {"item": "Б"}, record, Mock(), set(), 1, threading.Event())
        press.assert_called_once_with(form, 4, "escape")
        self.assertIn("0 matches", record["refused"])
        self.assertNotIn("selected_index", record)
