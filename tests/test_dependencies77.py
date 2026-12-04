"""Dependencies in a single 7.7 snapshot and its external reports."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import cli, dependencies77, ert_module
from test_lint77 import make_ert
from test_md77 import MODULES, md_bytes


class DependencyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.md, self.ert = self.root / '1Cv7.MD', self.root / 'Печать.ert'
        modules = dict(MODULES)
        modules['TypedText/ModuleText_Number1'] = ('Процедура Итог() Экспорт\nКонецПроцедуры\n'
                                                  'Процедура Скрытая()\nКонецПроцедуры\n')
        modules['TypedText/Transact_Number238'] = (
            'Процедура Провести()\n  Итог();\n  ОткрытьФорму("Документ.Выписка");\n'
            '  А = СоздатьОбъект("Справочник.Контрагенты");\n'
            '  ЗагрузитьВнешнююКомпоненту(КаталогИБ() + "FormEx.dll");\nКонецПроцедуры\n')
        extra = {f'{folder}/Dialog Stream': ert_module.encode_dialog('{"Dialogs"}')
                 for folder in MODULES if folder.endswith('/WorkBook')}
        self.md.write_bytes(md_bytes(modules=modules, extra=extra))
        self.ert.write_bytes(make_ert(
            'Procedure Review()\n  ИТОГ();\n  OpenForm("Журнал.Банк.ФормаСписка");\n'
            '  ОткрытьФормуМодально("Элемент.Договоры",,,1);\n'
            '  ОткрытьФорму("Элемент.Контрагенты");\n'
            '  LoadAddIn("panel.dll");\n'
            '  OpenForm("Документ." + Переменная); // Итог()\n'
            '  Объект.Итог(); Скрытая(); Сообщить("Итог()");\n'
            '  ОткрытьФорму("Элемент.Договоры",,,Флаг);\nEndProcedure'))

    def test_reads_form_export_object_and_component_uses(self):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(cli.main(['dependencies', str(self.md), str(self.root), '--format', 'json']), 0)
        uses = json.loads(output.getvalue())['uses']
        external = [row for row in uses if row['path'] == str(self.ert.resolve())]
        self.assertEqual([(r['target'], r['line'], r['column']) for r in external], [
            ('ГлобальныйМодуль.Итог', 2, 3), ('Журнал.Банк.ФормаСписка.ФормаСписка', 3, 12),
            ('Справочник.Договоры.ФормаГруппы', 4, 24), ('Справочник.Контрагенты.ФормаЭлемента', 5, 16),
            ('panel.dll', 6, 13)])
        self.assertTrue(all(r['procedure'] == 'Review' for r in external))
        internal = [r for r in uses if r['owner'] == 'Документ.Выписка']
        self.assertEqual([(r['kind'], r['target']) for r in internal], [
            ('export', 'ГлобальныйМодуль.Итог'), ('form', 'Документ.Выписка.Форма'),
            ('object', 'Справочник.Контрагенты'), ('component', 'КаталогИБ() + "FormEx.dll"')])
        filtered = dependencies77.dependencies(self.md, [self.ert], target='ГЛОБАЛЬНЫЙМОДУЛЬ.итог',
                                               owner='документ.выписка')
        self.assertEqual(filtered['uses'], internal[:1])

    def test_local_shadow_and_missing_form_are_excluded(self):
        self.ert.write_bytes(make_ert('Процедура Итог()\nКонецПроцедуры\nИтог();\n'
                                      'ОткрытьФорму("Обработка.НетФормы");'))
        self.assertEqual(dependencies77.dependencies(self.md, [self.ert], owner=str(self.ert.resolve()))['uses'], [])
