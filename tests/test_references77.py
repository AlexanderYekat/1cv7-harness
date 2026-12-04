"""References are tied to an exact metadata object in both MD and ERT modules."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import cli, ert_module
from test_lint77 import make_ert
from test_lint77_attributes import ATTRIBUTE_TEXT, record, section
from test_lint77_context import make_cfb, md_streams


TARGET = 'Документ.ЗаписьКнигиПокупок.ДатаОприходования'
OTHER = 'Документ.СчетФактураПолученный.ДатаОприходования'
OTHER_RECORD = '{"239","СчетФактураПолученный","","","8",\r\n' + section(
    'Head Fields', record(13028, 'ДатаОприходования', 'D')) + '}'
METADATA = (ATTRIBUTE_TEXT.replace('"Выписка"', '"ЗаписьКнигиПокупок"')
            .replace(record(13026, 'Основание', 'O'), record(13026, 'ДатаОприходования', 'D'))
            .replace('{"Documents",\r\n', '{"Documents",\r\n' + OTHER_RECORD + ',\r\n'))
FORM = ('Процедура Заполнить()\r\n'
        '    ДатаОприходования = ДатаДок;\r\n'
        'КонецПроцедуры\r\n')
ERT = ('Процедура Сформировать()\r\n'
       '    Док = СоздатьОбъект("Документ.ЗаписьКнигиПокупок");\r\n'
       '    Сообщить(Док.датаоприходования);\r\n'
       '    Сообщить("Док.ДатаОприходования"); // Док.ДатаОприходования\r\n'
       'КонецПроцедуры\r\n')


class ReferencesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='references77-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.md = self.root / '1Cv7.MD'
        streams = md_streams(
            Document__Document_Number238__WorkBook=FORM + (
                'Процедура Параметр(ДатаОприходования)\r\n'
                '    Сообщить(ДатаОприходования);\r\n'
                'КонецПроцедуры\r\n'
                'Процедура Локальная()\r\n'
                '    Перем ДатаОприходования;\r\n'
                '    Сообщить(ДатаОприходования);\r\n'
                'КонецПроцедуры\r\n'),
            Document__Document_Number239__WorkBook=FORM,
        )
        streams['Metadata/Main MetaData Stream'] = ert_module.encode_dialog(METADATA)
        self.md.write_bytes(make_cfb(streams))
        self.forms = self.root / 'ExtForms'
        self.forms.mkdir()
        self.form = self.forms / 'Книга покупок.ert'
        self.other_form = self.forms / 'Счёт-фактура.ert'
        self.form.write_bytes(make_ert(ERT))
        self.other_form.write_bytes(make_ert(ERT.replace('ЗаписьКнигиПокупок', 'СчетФактураПолученный')))
        (self.forms / 'не модуль.bsl').write_text(ERT, encoding='utf-8')

    def command(self, address, *inputs, fmt='json'):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = cli.main(['references', str(self.md), address, *map(str, inputs), '--format', fmt])
        return status, out.getvalue(), err.getvalue()

    def test_exact_owner_in_one_snapshot_and_external_erts(self):
        paths = (self.md, self.form, self.other_form)
        original = {path: path.read_bytes() for path in paths}
        status, out, err = self.command(TARGET.lower(), self.forms, self.form)
        self.assertEqual((status, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['metadata']['sha256'], hashlib.sha256(original[self.md]).hexdigest())
        self.assertEqual(report['target'], {'object_class': 'Документ', 'object_name': 'ЗаписьКнигиПокупок',
                                            'attribute': 'ДатаОприходования'})
        self.assertEqual(report['modules'], {'configuration': 2, 'external': 2})
        self.assertCountEqual(report['uses'], [
            {'path': str(self.md), 'module': 'Document/Document_Number238/WorkBook/MD Programm text',
             'procedure': 'Заполнить', 'line': 2, 'column': 5, 'expression': 'ДатаОприходования'},
            {'path': str(self.form), 'module': 'MD Programm text', 'procedure': 'Сформировать',
             'line': 3, 'column': 18, 'expression': 'Док.датаоприходования'},
        ])
        alternate = json.loads(self.command(OTHER, self.forms)[1])
        self.assertEqual(len(alternate['uses']), 2)
        self.assertEqual({(row['path'], row['module']) for row in alternate['uses']}, {
            (str(self.md), 'Document/Document_Number239/WorkBook/MD Programm text'),
            (str(self.other_form), 'MD Programm text'),
        })
        self.assertEqual(original, {path: path.read_bytes() for path in paths})

    def test_md_alone_empty_result_and_invalid_address(self):
        status, out, err = self.command(TARGET, fmt='text')
        self.assertEqual((status, err), (0, ''))
        self.assertIn(TARGET, out)
        self.assertIn('::Document/Document_Number238/WorkBook/MD Programm text:2:5', out)
        status, out, err = self.command('Документ.ЗаписьКнигиПокупок.Сумма')
        self.assertEqual((status, err), (0, ''))
        self.assertEqual(json.loads(out)['uses'], [])
        for bad in ('ДатаОприходования', 'Документ.Другой.ДатаОприходования'):
            status, out, err = self.command(bad)
            self.assertEqual((status, out), (2, ''))
            self.assertIn(bad, json.loads(err)['fatal_error'])
