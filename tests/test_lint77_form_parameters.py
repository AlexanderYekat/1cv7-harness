import unittest

from harness77 import lint77


OPEN = 'Открыта = ОткрытьФорму("Отчет#", П, Путь);'
READ = 'Ответ = П.Получить("Результат");'


def findings(*lines):
    source = lint77.Source('probe.1s', '', '\n'.join(lines))
    return [(d['line'], d['column'], d['severity']) for d in lint77.analyze([source])['diagnostics']
            if d['rule'] == 'L7720']


class FormParameterTests(unittest.TestCase):
    def test_position_and_original_value(self):
        self.assertEqual(findings('Процедура Тест(Путь)', 'П = СоздатьОбъект("СписокЗначений");',
                                  OPEN, READ, 'КонецПроцедуры'), [(4, 11, 'warning')])

    def test_read_original_list_and_form_parameter(self):
        self.assertEqual(findings('Исходный = СоздатьОбъект("СписокЗначений");', 'П = Исходный;',
                                  OPEN, 'Список = П.Форма.Параметр;', 'А = Список.Получить("Результат");',
                                  'Б = П.Форма.Параметр.Получить("Результат");',
                                  'В = Исходный.Получить("Результат");'), [])
        self.assertEqual(findings('Исходный = П;', OPEN, 'П = Исходный;', READ), [])

    def test_current_type_and_early_exit(self):
        self.assertEqual(findings(OPEN, 'Если (ТипЗначенияСтр(П) = "СписокЗначений") Тогда',
                                  READ, 'КонецЕсли;', READ), [(5, 11, 'warning')])
        self.assertEqual(findings(OPEN, 'Если "СписокЗначений" <> ТипЗначенияСтр(П) Тогда',
                                  'Возврат;', 'КонецЕсли;', READ), [])

    def test_context_check_and_guards_for_other_values_do_not_prove_list(self):
        self.assertEqual(findings(OPEN, 'Если ТипЗначенияСтр(П) = "Контекст" Тогда',
                                  'А = П.Форма.Параметр;', 'Иначе', READ, 'КонецЕсли;'), [(5, 11, 'warning')])
        for test in ('ТипЗначенияСтр(Другой) = "СписокЗначений"',
                     '(ТипЗначенияСтр(П) = "СписокЗначений") ИЛИ Флаг',
                     '(ТипЗначенияСтр(П) = "СписокЗначений") И ОткрытьФорму("Отчет#", П, Путь)'):
            with self.subTest(test=test):
                self.assertEqual(findings(OPEN, 'Если ' + test + ' Тогда', READ, 'КонецЕсли;'),
                                 [(3, 11, 'warning')])

    def test_guard_in_elsif_and_conjunction(self):
        self.assertEqual(findings(OPEN, 'Если Флаг Тогда Возврат;',
                                  'ИначеЕсли (ВРег(ТипЗначенияСтр(П)) = "СПИСОКЗНАЧЕНИЙ") И Другой Тогда',
                                  READ, 'Иначе', READ, 'КонецЕсли;'), [(6, 11, 'warning')])
        self.assertEqual(findings(OPEN, 'If Not (ValueTypeStr(П) = "ValueList") Then Return; EndIf;', READ), [])

    def test_new_open_inside_guard_and_conditional_assignment(self):
        self.assertEqual(findings(OPEN, 'Если ТипЗначенияСтр(П) = "СписокЗначений" Тогда',
                                  OPEN, READ, 'КонецЕсли;'), [(4, 11, 'warning')])
        self.assertEqual(findings(OPEN, 'Если Флаг Тогда П = Сохраненный; КонецЕсли;', READ),
                         [(3, 11, 'warning')])
        self.assertEqual(findings('Если Флаг Тогда', OPEN, 'Иначе', READ, 'КонецЕсли;', READ),
                         [(6, 11, 'warning')])

    def test_scope_receiver_argument_and_call_identity(self):
        self.assertEqual(findings('Процедура А()', OPEN, 'КонецПроцедуры', 'Процедура Б()', READ,
                                  'КонецПроцедуры'), [])
        for call in ('Объект.ОткрытьФорму("Отчет#", П, Путь);', 'ОткрытьФорму("Отчет#", Вход.П, П);',
                     'ОткрытьФормуМодально("Отчет#", П, Путь);', '// ' + OPEN, 'Сообщить("П.Получить()");'):
            with self.subTest(call=call):
                self.assertEqual(findings(call, READ), [])
        self.assertEqual(findings('Процедура ОткрытьФорму(А, Б, В)', 'КонецПроцедуры', OPEN, READ), [])

    def test_evaluation_order_and_aliases(self):
        self.assertEqual(findings('openFORM(F(A,B),', ' P, P.Get("path"));', 'Alias = p;',
                                  'P = Other;', 'A = Alias.gEt("result");', 'B = P.Get("x");'),
                         [(5, 11, 'warning')])
        self.assertEqual(findings(OPEN, 'П = П.Получить("X");', READ), [(2, 7, 'warning')])

    def test_loop_back_edge_and_exception_path(self):
        self.assertEqual(findings('Пока Флаг Цикл', READ, OPEN, 'КонецЦикла;'), [(2, 11, 'warning')])
        self.assertEqual(findings('Попытка', OPEN, 'ДругаяФункция();', 'П = 0;',
                                  'Исключение', READ, 'КонецПопытки;'), [(6, 11, 'warning')])
