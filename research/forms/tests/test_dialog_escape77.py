"""Task 118. An Escape response must never turn into a button click or regain focus."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import scenario77
from form_window77 import OwnedForm


class EscapeTests(unittest.TestCase):
    def setUp(self):
        self.step = scenario77.steps({"steps": [{"click": "Подбор"}, {"dialog": "Марка", "key": "Escape"}]})[1]
        self.field = {"class": "Edit", "hwnd": 8, "parent": 5, "id": 14, "enabled": True, "visible": True}
        self.window = {"class": "#32770", "hwnd": 5, "text": "Марка", "visible": True, "enabled": True,
                       "owner": 4, "owner_enabled": False, "children": [self.field]}
        self.form = Mock()
        self.form.window_record.return_value = deepcopy(self.window)
        self.form.active_focus.return_value = (5, 8)
        self.form.post_key.return_value = {"key": "Escape", "returned": True, "message": "WM_KEYDOWN/WM_KEYUP"}

    def answer(self):
        return OwnedForm.escape_dialog(self.form, self.window, self.step, self.field)

    def test_button_and_table_keys_are_distinct(self):
        self.assertEqual(self.step["kind"], "dialog")
        self.assertEqual(scenario77.steps({"steps": [{"key": "Down"}]})[0]["kind"], "key")
        for bad in ({"key": "Escape", "button": "Отмена"}, {"key": "Enter"}, {"key": 27}, {"key": ""}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                scenario77.steps({"steps": [{"click": "Подбор"}, {"dialog": "Марка", **bad}]})

    def test_only_focused_editor_receives_the_key(self):
        self.assertEqual(scenario77.answer_plan(self.step, self.window), (None, self.field, None))
        self.assertTrue(self.answer()["requested"])
        self.form.post_key.assert_called_once_with(8, "Escape", 27, False, allow_closed=True)
        self.form.send.assert_not_called()
        self.form.give_focus.assert_not_called()
        self.form.answer.assert_not_called()

    def test_changed_modal_and_foreign_owner(self):
        for change in ({"text": "Другое"}, {"enabled": False}, {"owner": 3}, {"owner_enabled": True},
                       {"visible": False}, {"children": []}, {"children": [self.field, self.field]},
                       {"children": [self.field, {"class": "Static", "text": "Не марка"}]},
                       {"children": [dict(self.field, hwnd=12)]}):
            with self.subTest(change=change):
                self.form.window_record.return_value = {**self.window, **change}
                self.assertIn("refused", self.answer())
        self.form.alive.return_value = False
        self.assertIn("refused", self.answer())
        self.form.post_key.assert_not_called()

    def test_focus_is_checked_again_after_typing(self):
        self.step["text"] = "TEST"
        self.form.replace_text.return_value = {"typed": True, "text_after": "TEST"}
        for state in ((None, 8), (6, 8), (5, 10), (5, None)):
            self.form.active_focus.side_effect = [(5, 8), state]
            self.assertIn("refused", self.answer())
        self.form.active_focus.side_effect = None
        self.form.within.return_value = False
        self.assertIn("refused", self.answer())
        self.form.post_key.assert_not_called()

    def test_posting_is_not_closure(self):
        result = {"window": self.window, "answer": self.answer()}
        self.assertIn("did not close", scenario77.judge(self.step, result, [], True))
