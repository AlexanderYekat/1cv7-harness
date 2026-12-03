import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from harness77 import print_forms77 as forms
from harness77.config77 import ConfigError, load_project, refresh_project_files
from stage4_fixtures import write_project
from test_md77 import md_bytes


class PrintFormTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.base = root / "base"
        self.base.mkdir()
        (self.base / "1Cv7.MD").write_bytes(md_bytes())
        self.project = write_project(root / "project")
        self.ert = self.project.parent / "form.ert"
        self.document = "Документ.Выписка"
        self.folder = self.base / "ExtForms" / "PrnForms"

    def load(self, **options):
        return forms.PrintForm.load(self.ert, [self.document], **options)

    def test_cli_register_and_filtered_listing_match_the_accounting_descriptor(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(forms.main(["register", "--base", str(self.base), "--ert", str(self.ert),
                                         "--document", "документ.выписка", "--title", "Форма А", "--button", "Акт"]), 0)
        self.assertTrue(json.loads(output.getvalue())["changed"])
        descriptor = self.folder / "form.efd"
        self.assertEqual(descriptor.read_bytes(), ('Объект="Документ.Выписка"\r\nНазвание=Форма А\r\nКнопка=Акт').encode("cp1251"))
        self.assertEqual((self.folder / "form.ert").read_bytes(), self.ert.read_bytes())
        before = descriptor.stat().st_mtime_ns
        self.assertFalse(forms.register(self.base, self.load())["changed"])
        self.assertEqual(descriptor.stat().st_mtime_ns, before)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(forms.main(["list", "--base", str(self.base), "--document", self.document]), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["title"], "Форма А")
        self.assertEqual(forms.registrations(self.base, "Документ.Другой"), [])

    def test_existing_uppercase_registration_keeps_other_objects_and_titles(self):
        self.folder.mkdir(parents=True)
        (self.folder / "FORM.ERT").write_bytes(self.ert.read_bytes())
        descriptor = self.folder / "FORM.EFD"
        descriptor.write_bytes('Объект="Справочник.Банки", "Элемент.Банки"\r\nНазвание=А=Б\r\nКнопка=Б'.encode("cp1251"))
        row = forms.register(self.base, self.load())
        self.assertEqual(row["objects"], ["Справочник.Банки", "Элемент.Банки", self.document])
        self.assertEqual((row["ert"], row["efd"], row["title"], row["button"]), ("FORM.ERT", "FORM.EFD", "А=Б", "Б"))
        row = forms.register(self.base, self.load(title="Другая подпись"))
        self.assertEqual(forms.registrations(self.base)[0]["objects"], row["objects"])
        self.assertEqual(forms.Descriptor.read(descriptor.read_bytes()).title, "Другая подпись")

    def test_rejects_conflicting_binary_or_unknown_descriptor_without_overwriting(self):
        self.folder.mkdir(parents=True)
        ert = self.folder / "form.ert"
        ert.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "другим содержимым"):
            forms.register(self.base, self.load())
        self.assertEqual(ert.read_bytes(), b"other")
        self.assertFalse((self.folder / "form.efd").exists())
        ert.unlink()
        (self.folder / "form.efd").write_bytes(b"other descriptor")
        with self.assertRaises(ValueError):
            forms.register(self.base, self.load())
        self.assertFalse(ert.exists())

    def test_refuses_unknown_document_bad_ert_and_injected_titles(self):
        with self.assertRaisesRegex(ValueError, "нет Документ"):
            forms.register(self.base, forms.PrintForm.load(self.ert, ["Документ.Несуществующий"]))
        for label in ("", "А\r\nОбъект=", "\0", "😀"):
            with self.assertRaises(ValueError):
                self.load(title=label)
        self.ert.write_bytes(b"invalid ERT")
        with self.assertRaisesRegex(ValueError, "ERT"):
            self.load()
        self.assertFalse(self.folder.exists())

    def test_failed_publication_can_be_retried_and_orphan_is_visible_in_listing(self):
        with patch.object(forms, "_write_descriptor", side_effect=OSError("write failed")), self.assertRaises(OSError):
            forms.register(self.base, self.load())
        self.assertFalse((self.folder / "form.ert").exists())
        self.assertEqual(forms.registrations(self.base), [])
        forms.register(self.base, self.load())
        (self.folder / "form.ert").unlink()
        self.assertFalse(forms.registrations(self.base)[0]["available"])
        self.assertTrue(forms.register(self.base, self.load())["changed"])
        self.assertTrue(forms.registrations(self.base)[0]["available"])

    def test_profile_inputs_are_relative_and_revalidated(self):
        with self.project.open("a", encoding="utf-8") as stream:
            stream.write('\n[[configuration.print_forms]]\nert="form.ert"\ndocuments=["Документ.Выписка"]\n')
        project = load_project(self.project)
        self.assertTrue(project.uses_base_copy)
        self.assertEqual(project.print_forms[0].path, self.ert)
        self.ert.write_bytes(b"bad")
        with self.assertRaises(ConfigError):
            refresh_project_files(project)
