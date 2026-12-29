"""Автономные примеры задачи 148. Все MD и тексты создаются здесь."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from harness77 import lint77, metadata77, query77
from test_lint77_attributes import record, section
from test_metadata77 import make_md


def synthetic_md(register="Запасы", *, broken=False):
    catalog = '{"1","Склады",' + section("Params", record(11, "Адрес"), record(12, "Акт", "O", 2)) + '}'
    doc = ('{"2","Приход",' + section("Head Fields", record(21, "Склад", "B", 1),
                                     record(22, "Основание", "O")) + ','
           + section("Table Fields", record(23, "Цена", "N")) + '}')
    stock = ('{"3","' + register + '",' + section("Props", record(31, "Склад", "B", 1)) + ','
             + section("Figures", record(32, "Количество", "N")) + ','
             + section("Flds", record(33, "Партия", "?" if broken else "S")) + '}')
    return make_md('{' + ','.join(['{"MainDataContDef","1"}', '{"TaskItem",{"4","Учебная"}}',
                                   section("SbCnts", catalog), section("Documents", doc),
                                   section("GenJrnlFldDef", record(41, "Автор")),
                                   section("Registers", stock)]) + '}')


SAMPLE = """Период с НачДата по КонДата;
Склад = Регистр.Запасы.Склад;
Кол = Регистр.Запасы.Количество;
Условие (Склад = ВыбСклад);
Группировка Склад;
Функция Всего = Сумма(Кол);"""
SOURCE = "Склад = Регистр.Запасы.Склад;"
CREATE = 'З = СоздатьОбъект("Запрос");\n'
FIRST_CALL = CREATE + f'З.Выполнить("{SOURCE}");\n'
IF_RECEIVER = "Если Ф Тогда К = Левый; Иначе К = Правый; КонецЕсли;"
ALIASES = "Процедура Проверка(Ф, П, Х)\n" + FIRST_CALL + "Левый = П; Правый = Левый;\n"
END_IF = "Если Ф Тогда Х = 1; КонецЕсли"
GROUPED_CALL = "(З).Выполнить(Т)"
CHOICE_CALL = "?(Ф, З, З).Выполнить(Т)"
OPEN_STRING = SOURCE + '\nУсловие(Склад.Адрес = "А ""Б"" В);'
BY_REFERENCE = ("""Процедура Настроить(А, Б)
А = СоздатьОбъект("Запрос");
Б = СоздатьОбъект("ТаблицаЗначений");
КонецПроцедуры
Процедура Проверка(Ф, Х)
""" + FIRST_CALL + 'Левый = ""; Правый = "";\nНастроить(Левый, Правый);\n')
BROKEN_FILTER = (SOURCE + '\nУсловие(Склад = ВыбСклад);\nУсловие(Склад.Адрес = "Текст);\n'
                 'ВыбСклад = Документ.Приход.Склад;')
EMPTY_BRANCHES = CREATE + """Если Флаг Тогда
Т = "А = ;";
Иначе
Т = "А = ;";
КонецЕсли;
З.Выполнить(Т);"""


def literal_call(query):
    return CREATE + 'З.Выполнить("' + query.replace('"', '""').replace("\n", "\n|") + '");'


class QueryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.md = metadata77.Metadata(synthetic_md())

    def analyze(self, text, status="passed", *, module=False, expected=(), md=None):
        result = query77.analyze(text, self.md if md is None else md, module=module, expect_filter=expected)
        self.assertEqual(result["status"], status, result)
        self.assertEqual(result["complete"], status != "blocked")
        if status == "passed":
            self.assertEqual(result["diagnostics"], [])
        else:
            self.assertTrue(result["diagnostics"])
        return result

    def test_report_and_parameter_uses(self):
        report = self.analyze(SAMPLE, expected=("выбсклад",))
        self.assertEqual(report["metadata"], self.md.public())
        query, = report["queries"]
        self.assertTrue(query["complete"])
        self.assertEqual([s["variable"] for s in query["sources"]], ["Склад", "Кол"])
        self.assertEqual(query["sources"][0]["object"], dict(text="Регистр.Запасы", line=2, column=9))
        self.assertEqual([(p["name"], p["line"], p["column"], p["usage"], p["in_filter"])
                          for p in query["parameters"]],
                         [("НачДата", 1, 10, "start", False), ("КонДата", 1, 21, "end", False),
                          ("ВыбСклад", 4, 18, "condition", True)])
        self.assertEqual(query["period"]["start"], dict(text="НачДата", line=1, column=10, kind="parameter"))
        self.assertEqual(query["period"]["end"], dict(text="КонДата", line=1, column=21, kind="parameter"))
        self.assertEqual(query["conditions"], [dict(text="Условие (Склад = ВыбСклад)", line=4,
                                                    column=1, parameters=["ВыбСклад"])])
        self.assertEqual(query["filters"], [dict(name="выбсклад", in_filter=True)])
        self.assertEqual(query["groupings"][0]["by"], dict(text="Склад", line=5, column=13))
        function, = query["functions"]
        self.assertEqual((function["name"], function["alias"], function["line"]), ("Сумма", "Всего", 6))
        self.assertEqual(function["argument"], dict(text="Кол", line=6, column=23))
        self.assertEqual([r["declaration"]["line"] for r in query["references"]], [2, 2, 3])
        self.assertTrue(all(r["resolved"] for r in query["references"]))

    def test_expected_filter_is_explicit_and_does_not_count_other_occurrences(self):
        text = ("""Период с ВыбСклад по '31.12.2026'; // Условие(Склад = ВыбСклад);
Условие (Склад = Склад И Склад.Адрес <> "ВыбСклад");\n""" + SOURCE)
        self.analyze(text)
        report = self.analyze(text, "failed", expected=("ВыбСклад", "Склад"))
        self.assertEqual([d["rule"] for d in report["diagnostics"]], ["missing_filter"] * 2)
        q, = report["queries"]
        self.assertEqual([f["in_filter"] for f in q["filters"]], [False, False])
        self.assertEqual(q["conditions"][0]["parameters"], [])
        self.assertEqual(q["period"]["end"]["kind"], "date")
        self.assertEqual([p["usage"] for p in q["parameters"]], ["start"])

    def test_dates_strings_comments_and_explicit_parameter(self):
        text = ("""// А = ; Б = Документ.Нет.Нет;
Период с '01.01.2026' по '31.01.2026';
Условие (Склад.Адрес = "Текст ""Б = ;"" // Условие(Ложь)" ИЛИ (Склад В &Список));
Условие (Склад.Адрес <> 'Дата; Ложь = ;'); // Группировка Нет;
""" + SOURCE)
        q, = self.analyze(text)["queries"]
        self.assertEqual(len(q["sources"]), 1)
        self.assertEqual(q["groupings"], [])
        self.assertEqual([p["text"] for p in q["parameters"]], ["&Список"])
        self.assertEqual([c["parameters"] for c in q["conditions"]], [["Список"], []])
        self.assertEqual(q["period"]["start"]["kind"], "date")

    def test_field_error_at_segment_start(self):
        text = "Период с А по Б;\r\n  Кол = Регистр.Запасы.Количство;"
        issue, = self.analyze(text, "failed")["diagnostics"]
        self.assertEqual((issue["rule"], issue["path"], issue["segment"], issue["line"], issue["column"]),
                         ("unknown_field", "Регистр.Запасы.Количство", "Количство", 2, 24))

    def test_references_and_expanded_error_path(self):
        text = SOURCE + "\nУсловие(склад.Акт.Нет = Выбор);\nГруппировка Склад.Акт.Автор;"
        report = self.analyze(text, "failed")
        error, = report["diagnostics"]
        self.assertEqual((error["path"], error["segment"], error["line"], error["column"]),
                         ("Регистр.Запасы.Склад.Акт.Нет", "Нет", 2, 19))
        q, = report["queries"]
        self.assertEqual(q["references"][0]["declaration"], dict(text="Склад", line=1, column=1))
        self.assertEqual(q["fields"][-1]["part"], "GenJrnlFldDef")
        self.assertEqual(q["fields"][-1]["owner"], "Документ.Приход")

    def test_chains_both_targets_general_register_and_table_fields(self):
        q, = self.analyze("""П = рЕгиСтр.ЗАПАСЫ.партия;
Ц = Справочник.Склады.Акт.Цена;
С = Документ.Приход.Склад.Адрес;
А = Документ.Приход.ТекущийДокумент.Автор;
Б = Справочник.Склады.ТекущийЭлемент;
Группировка б.адрес;
Условие(ц > 0 И Регистр.Запасы.Количество >= Лимит);""")["queries"]
        self.assertEqual([f["part"] for f in q["fields"]],
                         ["Flds", "Params", "Table Fields", "Head Fields", "Params", "self",
                          "GenJrnlFldDef", "self", "Params", "Figures"])
        self.assertEqual(q["fields"][1]["target"], "Документ.Приход")
        self.assertEqual(q["fields"][3]["target"], "Справочник.Склады")
        self.assertEqual(q["fields"][0]["name"], "Партия")

    def test_different_selected_metadata(self):
        other = metadata77.Metadata(synthetic_md("Остатки"))
        self.analyze(SOURCE)
        error, = self.analyze(SOURCE, "failed", md=other)["diagnostics"]
        self.assertEqual((error["rule"], error["segment"], error["column"]), ("unknown_object", "Запасы", 17))
        renamed = SOURCE.replace("Запасы", "Остатки")
        self.analyze(renamed, md=other)
        self.analyze(renamed, "failed")

    def test_unconfirmed_link_is_a_limit(self):
        for text in ("Д = Документ.Приход.Основание.Автор;",
                     "Д = Документ.Приход.Основание; Группировка Д.Автор;",
                     "Д = Регистр.Запасы.Количество.Автор;"):
            with self.subTest(text=text):
                issue, = self.analyze(text, "blocked")["diagnostics"]
                self.assertEqual((issue["rule"], issue["segment"], issue["column"]),
                                 ("unresolved_link", "Автор", text.index("Автор") + 1))

    def test_numbered_link_needs_one_target_in_its_own_class(self):
        def kind(code, name, *fields):
            attributes = section("Params" if code == "B" else "Head Fields", *fields)
            return '{"1","' + name + '",' + attributes + '}'

        for code, other in (("B", "O"), ("O", "B")):
            # Номер 1 в другом классе не мешает однозначной ссылке.
            owner = section(metadata77.SECTIONS[other], kind(other, "Приход",
                            record(21, "Склад", code, 1), record(22, "Своя", other, 1)))
            path = metadata77.TYPES[other] + ".Приход"
            for order in ("АБ", "БА", ""):
                with self.subTest(code=code, order=order):
                    kinds = section(metadata77.SECTIONS[code],
                                    *(kind(code, name, record(11, "Внутри" + name)) for name in order))
                    md = metadata77.Metadata(make_md('{{"MainDataContDef","1"},' + kinds + ',' + owner + '}'))
                    self.analyze(f"П = {path}.Своя.Своя;", md=md)
                    for tail in (";", ".ВнутриБ;", "; Группировка П.ВнутриБ;"):
                        text = f"П = {path}.Склад{tail}"
                        result = self.analyze(text, "blocked", md=md)
                        issue, = result["diagnostics"]
                        self.assertEqual((issue["rule"], issue["segment"], issue["column"]),
                                         ("unresolved_link", "Склад", text.index("Склад") + 1))
                        self.assertIn("повторяется" if order else "отсутствует", issue["message"])
                        self.assertFalse(result["queries"][0]["sources"][0]["resolved"])
                        field, = result["queries"][0]["fields"]
                        self.assertEqual(field["name"], "Склад")
                        self.assertIsNone(field["target"])

    def test_kind_zero_only_limits_continuation(self):
        report = self.analyze("П = Документ.Приход.Основание; Группировка П;")
        self.assertTrue(report["queries"][0]["references"][0]["resolved"])
        self.assertIsNone(report["queries"][0]["fields"][0]["target"])

    def test_broken_md_including_lazy_attribute_index(self):
        broken_general = section("GenJrnlFldDef", record(41, "Автор", "?"))
        without_objects = make_md('{{"MainDataContDef","1"},' + broken_general + '}')
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "1Cv7.MD"
            for data in (None, b"bad", synthetic_md(broken=True), without_objects):
                if data:
                    path.write_bytes(data)
                result = self.analyze(SAMPLE, "blocked", md=path)
                self.assertIsNone(result["metadata"])
                self.assertEqual([d["rule"] for d in result["diagnostics"]], ["metadata"])
                self.assertFalse(result["queries"][0]["complete"])
                self.assertFalse(result["queries"][0]["sources"][0]["resolved"])

    def test_unknown_grouping_and_function_variable_are_not_parameters(self):
        for clause in ("Группировка Потеря;", "Функция Итог = Сумма(Потеря);"):
            with self.subTest(clause=clause):
                report = self.analyze(SOURCE + clause, "failed")
                self.assertEqual(report["diagnostics"][0]["rule"], "unknown_variable")
                self.assertEqual(report["queries"][0]["parameters"], [])

    def test_unsupported_and_unfinished_text_cannot_pass(self):
        for fragment in ("Порядок Склад;", "Условие (Склад = );", "Условие (НЕ (Склад = А);",
                         "Функция Р = Неизвестно(Склад);", "Период с Дата;", 'Условие (Склад = "Б = ;',
                         "Х = Журнал.Инвентаризация.Х;", "С = Регистр.Запасы.Склад + Х;"):
            with self.subTest(fragment=fragment):
                report = self.analyze(SOURCE + "\n" + fragment, "blocked")
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"]), ("unsupported", 2))
                self.assertTrue(report["queries"][0]["sources"][0]["resolved"])
        self.analyze("// нет запроса", "blocked")

    def test_l7725_at_equals_in_module_and_literal_concatenation(self):
        text = (CREATE + 'Т = "// источник\n  |Б77 = ; Группировка Б77;";\n'
                'Х = З.Выполнить(Т);\nХ = З.Выполнить("Б = ;");\n'
                'Q = CreateObject("Query");\nX = Q.Execute("А " + "= " + ";");')
        report = self.analyze(text, "failed", module=True)
        self.assertEqual([(d["rule"], d["line"], d["column"], d["text"]) for d in report["diagnostics"]],
                         [("L7725", 3, 8, "="), ("L7725", 5, 20, "="), ("L7725", 7, 23, "=")])
        for ending in ("", " // продолжения нет", " // комментарий\n;"):
            issue, = self.analyze("Имя =" + ending, "failed")["diagnostics"]
            self.assertEqual((issue["rule"], issue["column"]), ("L7725", 5))

    def test_l7725_matches_linter_after_join(self):
        for text, expected in (
            (EMPTY_BRANCHES, [(3, 8), (5, 8)]),
            (EMPTY_BRANCHES.replace('"А = ;"', '"А " + "= " + ";"'), [(3, 13), (5, 13)]),
            (EMPTY_BRANCHES.replace('"А = ;"', '"// Б = ;"', 1), [(5, 8)]),
            (EMPTY_BRANCHES.replace('"А = ;"', '"Условие(К = ""Б = ;"");"', 1), [(5, 8)]),
            (EMPTY_BRANCHES.replace('Иначе\n', 'ИначеЕсли В Тогда\nТ = "Б =";\nИначе\n'),
             [(3, 8), (5, 8), (7, 8)]),
        ):
            with self.subTest(text=text):
                lint = lint77.analyze([lint77.Source("test.1s", "", text)])
                report = self.analyze(text, "blocked", module=True)
                for result in (lint, report):
                    self.assertEqual(sorted((d["line"], d["column"]) for d in result["diagnostics"]
                                            if d["rule"] == "L7725"), expected)
                issues = report["diagnostics"]
                self.assertEqual([(d["rule"], d["severity"], d["query"], d["text"]) for d in issues],
                                 [("dynamic", "warning", 1, "КонецЕсли")] +
                                 [("L7725", "warning", 1, "=")] * len(expected))
                self.assertTrue(all(d["alternative"] for d in issues[1:]))
                self.assertFalse(report["queries"][0]["complete"])

    def test_l7725_checks_whole_alternatives_including_prefix_and_suffix(self):
        text = (CREATE + 'Начало = "П = ; А ";\nЕсли Ф Тогда\nТ = Начало + "=";\n'
                'Иначе\nТ = Начало + "= Регистр.Запасы.Склад";\nКонецЕсли;\n'
                'Копия = Т; З.Выполнить(Копия + "; Б = ;");')
        report = self.analyze(text, "blocked", module=True)
        locations = [(d["line"], d["column"]) for d in report["diagnostics"] if d["rule"] == "L7725"]
        self.assertCountEqual(locations, [(2, 13), (4, 15), (8, text.splitlines()[7].index("= ;") + 1)])
        for suffix in ('"Регистр.Запасы.Склад;"', "Хвост"):
            with self.subTest(suffix=suffix):
                changed = text.replace('"; Б = ;"', suffix)
                result = self.analyze(changed, "blocked", module=True)
                self.assertEqual([(d["line"], d["column"]) for d in result["diagnostics"]
                                  if d["rule"] == "L7725"], [(2, 13)])

    def test_l7725_does_not_mix_correlated_or_unknown_fragments(self):
        text = (CREATE + 'Если Ф Тогда\nТ = "А ="; У = "Регистр.Запасы.Склад;";\n'
                'Иначе\nТ = "// Б ="; У = ";";\nКонецЕсли;\nЗ.Выполнить(Т + У);')
        for source in (text, EMPTY_BRANCHES.replace('"А = ;"', "Вставка", 1),
                       EMPTY_BRANCHES.replace('З.Выполнить(Т)', 'З.Выполнить("//" + Т)')):
            with self.subTest(source=source):
                result = self.analyze(source, "blocked", module=True)
                self.assertEqual({d["rule"] for d in result["diagnostics"]}, {"dynamic"})

    def test_continuations_escaped_quotes_and_split_identifier(self):
        text = (CREATE + 'Т = "Условие (Склад.Адрес = ""Б = ;""); // В = ;\r\n'
                '   // пропуск "" З.Выполнить(""Ложно = ;"");\r\n\r\n'
                '   |Склад = Регистр." + "Запасы.Скл" + "ад;\n'
                '  |Условие(Склад.Адрес = ""текст"" И Склад.Ош" + "ибка = П);";\n'
                'Копия = (Т);\nХ = З.Выполнить(Копия);')
        report = self.analyze(text, "failed", module=True)
        issue, = report["diagnostics"]
        self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                         ("unknown_field", "Ошибка", 6, text.splitlines()[5].index("Ош") + 1))
        q, = report["queries"]
        self.assertEqual(q["fields"][0]["text"], "Склад")
        self.assertEqual(q["fields"][0]["column"], text.splitlines()[4].index("Скл\"") + 1)
        self.assertEqual(q["conditions"][0]["text"], 'Условие (Склад.Адрес = "Б = ;")')

    def test_only_query_calls_in_their_local_scope(self):
        text = ('Процедура Первая()\n' + CREATE + 'Т = "Б = ;";\nКонецПроцедуры\n'
                'Процедура Вторая()\nТаб = СоздатьОбъект("ТаблицаЗначений");\n'
                'Таб.Выполнить("В = ;"); // З.Выполнить("Г = ;");\n'
                'Стр = "З.Выполнить(""Д = ;"");";\n' + CREATE + 'К = З;\n'
                'Т = "Склад = Регистр." + "Запасы.Склад;";\n'
                'К.Выполнить(Т + "Группировка Склад;");\nКонецПроцедуры')
        q, = self.analyze(text, module=True)["queries"]
        self.assertEqual(q["groupings"][0]["by"]["text"], "Склад")
        self.assertEqual(q["call"]["text"], "К")
        empty = self.analyze('Таб = СоздатьОбъект("ТаблицаЗначений"); Таб.Выполнить("В = ;");',
                             "blocked", module=True)
        self.assertEqual(empty["queries"], [])
        self.assertEqual(empty["diagnostics"][0]["rule"], "no_query")

    def test_second_query_constructor_with_static_expression(self):
        for constructor in ('СоздатьОбъект(("Запрос"))', 'СоздатьОбъект("Зап" + "рос")',
                            'CreateObject((("Qu") + "ErY"))', 'СоздатьОбъект(("зАп" + Окончание))'):
            for argument, status, rule, column in (
                ('"Р = Регистр.Запасы.Ошб;"', "failed", "unknown_field", 33),
                ('"Р = Регистр.Запасы.Количество;" + Х', "blocked", "dynamic", 48),
            ):
                with self.subTest(constructor=constructor, argument=argument):
                    setup = 'Окончание = "РОС"; ' if "Окончание" in constructor else ""
                    text = FIRST_CALL + f"{setup}З = {constructor};\nЗ.Выполнить({argument});"
                    report = self.analyze(text, status, module=True)
                    self.assertEqual([q["status"] for q in report["queries"]], ["passed", status])
                    issue, = report["diagnostics"]
                    self.assertEqual((issue["query"], issue["rule"], issue["line"], issue["column"]),
                                     (2, rule, 4, column))

    def test_constructor_excludes_other_objects_and_limits_unknown_types(self):
        for arg in ('("Таблица" + "Значений")', '("Запросы")', '"Зап""рос"', '?(Ф, "Таблица", "Список")'):
            with self.subTest(arg=arg):
                text = FIRST_CALL + f'З = СоздатьОбъект({arg});\nЗ.Выполнить("А = ;");'
                report = self.analyze(text, module=True)
                self.assertEqual([q["call"]["line"] for q in report["queries"]], [2])
        for arg in ('Тип', '"Зап" + Х', '?(Ф, "Запрос", "ТаблицаЗначений")'):
            with self.subTest(arg=arg):
                text = FIRST_CALL + f'З = СоздатьОбъект({arg});\nЗ.Выполнить("А = ;");'
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual(len(report["queries"]), 1)
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("receiver", 4, 1))

    def test_known_type_name_can_be_reused(self):
        for value in ('"За" + "прос"', '?(Ф, "Query", "ЗАПРОС")'):
            with self.subTest(value=value):
                text = (f'Вид = {value};\nЗ = СоздатьОбъект(Вид);\nЗ.Выполнить("{SOURCE}");\n'
                        'З = СоздатьОбъект((Вид));\nЗ.Выполнить("А = ;");')
                report = self.analyze(text, "failed", module=True)
                self.assertEqual([q["call"]["line"] for q in report["queries"]], [3, 5])
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("L7725", 5, 16))

    def test_grouped_receiver_and_immediate_constructor(self):
        for receiver, name in (("((З))", "З"), ('СоздатьОбъект(("Запрос"))', "СоздатьОбъект"),
                               ('(CreateObject("Qu" + "ery"))', "CreateObject")):
            with self.subTest(receiver=receiver):
                text = FIRST_CALL + f'{receiver}.Выполнить("А = ;");'
                report = self.analyze(text, "failed", module=True)
                first, second = report["queries"]
                self.assertEqual(first["status"], "passed")
                self.assertEqual(second["call"], dict(text=name, line=3, column=receiver.index(name)+1))
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["query"]), ("L7725", 2))
        for receiver in ("Фабрика(З)", "Объект.Если(З)", "Объект.З", 'Объект.СоздатьОбъект("Запрос")',
                         'СоздатьОбъект("ТаблицаЗначений")'):
            with self.subTest(receiver=receiver):
                result = self.analyze(FIRST_CALL + f'{receiver}.Выполнить("А = ;");', module=True)
                self.assertEqual(len(result["queries"]), 1)

    def test_second_call_on_conditional_receiver(self):
        for argument, status, rule, token, column in (
            ('"Р = Регистр.Запасы.Ошб;"', "failed", "unknown_field", "Ошб", 42),
            ('"Р = Регистр.Запасы.Количество;" + Х', "blocked", "dynamic", "Х", 57),
            ('"А = ;"', "failed", "L7725", "=", 25),
        ):
            with self.subTest(argument=argument):
                text = FIRST_CALL + f'?(Ф, З, З).Выполнить({argument});'
                report = self.analyze(text, status, module=True)
                first, second = report["queries"]
                self.assertEqual(first["status"], "passed")
                self.assertEqual(second["call"], dict(text="?", line=3, column=1))
                self.assertEqual((second["status"], second["complete"]), (status, status != "blocked"))
                issue, = report["diagnostics"]
                self.assertEqual((issue["query"], issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 (2, rule, token, 3, column))
                if rule == "dynamic":
                    self.assertTrue(second["sources"][0]["resolved"])

    def test_nested_conditional_receiver_uses_the_type_of_each_branch(self):
        prefix = FIRST_CALL + 'К = З; Вид = "Query";\n'
        for receiver in ('?(Ф, К, CreateObject(Вид))',
                         '((?(Ф, (з), ?(Г, К, СоздатьОбъект("Зап" + "рос")))))'):
            with self.subTest(receiver=receiver):
                text = prefix + f'Ответ = {receiver}.Execute("{SOURCE}");'
                first, second = self.analyze(text, module=True)["queries"]
                self.assertEqual(first["call"]["line"], 2)
                self.assertEqual(second["call"], dict(text="?", line=4, column=text.splitlines()[3].index("?")+1))
                self.assertTrue(second["sources"][0]["resolved"])

    def test_conditional_receiver_does_not_assume_a_query(self):
        prefix = FIRST_CALL + 'Таб = СоздатьОбъект("ТаблицаЗначений");\n'
        for receiver in ("?(Ф, З, Таб)", "?(Ф, Неизвестный, З)", "?(Смена(З), З, З)",
                         "?((), З, З)", "?(Ф, З)", "?(Ф, З, ?(, З, З))"):
            with self.subTest(receiver=receiver):
                text = prefix + f'{receiver}.Выполнить("А = ;");'
                report = self.analyze(text, "blocked", module=True)
                first, = report["queries"]
                self.assertEqual(first["status"], "passed")
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 ("receiver", "?", 4, 1))
        for receiver in ('?(Ф, Таб, СоздатьОбъект("СписокЗначений"))', "Фабрика(?(Ф, З, З))"):
            with self.subTest(receiver=receiver):
                text = prefix + f'{receiver}.Выполнить("А = ;");'
                self.assertEqual(len(self.analyze(text, module=True)["queries"]), 1)

    def test_uncertain_conditional_receiver_survives_assignment_and_copy(self):
        prefix = 'Процедура Проверка(Ф, Левый, Правый, Х)\n' + FIRST_CALL
        for choice, argument in (("?(Ф, Левый, Правый)", '"Р = Регистр.Запасы.Количество;" + Х'),
                                 ("?((), З, З)", '"А = ;"'),
                                 ("?(Ф, Левый, ?(Ф, Левый, Правый))", '"Р = Регистр.Запасы.Ошб;"')):
            for setup, receiver, site in (
                ("", choice, ("?", 4, 1)),
                (f"К = {choice};\n", "К", ("К", 5, 1)),
                (f"К = ({choice});\nКопия = ((к));\n", "  (Копия)", ("Копия", 6, 4)),
            ):
                with self.subTest(choice=choice, receiver=receiver):
                    text = prefix + setup + f'{receiver}.Выполнить({argument});\nКонецПроцедуры'
                    report = self.analyze(text, "blocked", module=True)
                    first, = report["queries"]
                    self.assertEqual((first["status"], first["complete"]), ("passed", True))
                    issue, = report["diagnostics"]
                    self.assertEqual((issue["rule"], issue["limit"]), ("receiver", True))
                    self.assertEqual((issue["text"], issue["line"], issue["column"]), site)
                    self.assertNotIn("query", issue)

    def test_conditional_alias_keeps_text_and_can_be_reassigned(self):
        prefix = FIRST_CALL + 'К = ?(Ф, Левый, Правый);\nКопия = К;\n'
        text = prefix + 'З.Выполнить(Копия);\nК = З;\nК.Execute("А = ;");\nКопия.Выполнить("Б = ;");'
        report = self.analyze(text, "blocked", module=True)
        self.assertEqual([q["status"] for q in report["queries"]], ["passed", "blocked", "failed"])
        self.assertCountEqual([(d["rule"], d["text"], d["line"], d.get("query")) for d in report["diagnostics"]],
                              [("dynamic", "?", 3, 2), ("L7725", "=", 7, 3), ("receiver", "Копия", 8, None)])
        gap, = report["queries"][1]["fragments"]
        self.assertEqual([item["text"] for item in gap["alternatives"]], ["Левый", "Правый"])
        other = 'Копия = СоздатьОбъект("ТаблицаЗначений");\nКопия.Выполнить("Б = ;");'
        self.assertEqual(len(self.analyze(prefix + other, module=True)["queries"]), 1)

    def test_if_join_keeps_unknown_receiver_after_a_successful_query(self):
        prefix = "Процедура Проверка(Ф, Левый, Правый, Х)\n" + FIRST_CALL + IF_RECEIVER + "\n"
        self.check_unknown_receiver(prefix, first_call=3, second_call=5)

    def test_if_join_after_one_call_with_two_by_reference_arguments(self):
        for choice in (IF_RECEIVER, "К = ?(Ф, Левый, Правый);"):
            with self.subTest(choice=choice):
                self.check_unknown_receiver(BY_REFERENCE + choice + "\n", first_call=7, second_call=11)

    def test_if_join_of_copies_of_one_unknown_value(self):
        for source in ("П", "Фабрика()", "Объект.Поле"):
            prefix = ALIASES.replace("Левый = П;", f"Левый = {source};")
            for choice in (IF_RECEIVER, "К = ?(Ф, Левый, Правый);"):
                with self.subTest(source=source, choice=choice):
                    self.check_unknown_receiver(prefix + choice + "\n", first_call=3, second_call=6)

    def test_same_origin_keeps_one_gap_and_distinct_receiver_sites(self):
        for choice in (IF_RECEIVER, "К = ?(Ф, Левый, Правый);", "К = Правый;",
                       "Если Ф Тогда К = Левый; Иначе Возврат; КонецЕсли;"):
            with self.subTest(choice=choice):
                text = (ALIASES + choice + '\nКопия = (К);\nК.Выполнить("А = ;");\n'
                        'З.Выполнить(Копия);\nК = З;\nК.Execute("А = ;");\n'
                        '  (Копия).Выполнить(Х);\nКонецПроцедуры')
                result = self.analyze(text, "blocked", module=True)
                self.assertEqual([q["status"] for q in result["queries"]], ["passed", "blocked", "failed"])
                self.assertCountEqual([(d["rule"], d["text"], d["line"], d["column"], d.get("query"))
                                       for d in result["diagnostics"]],
                                      [("receiver", "К", 7, 1, None), ("dynamic", "П", 4, 9, 2),
                                       ("L7725", "=", 10, 14, 3), ("receiver", "Копия", 11, 4, None)])
                fragment, = result["queries"][1]["fragments"]
                self.assertNotIn("alternatives", fragment)

    def test_unresolved_name_and_formal_parameter_are_possible_receivers(self):
        prefix = "Процедура Проверка(П)\n" + FIRST_CALL
        for receiver, setup in (("П", ""), ("Внешний", ""), ("П", 'П = "Строка";\n'),
                                ("К", "К = Внешний;\n"), ("К", "К = П;\n")):
            with self.subTest(receiver=receiver, setup=setup):
                text = prefix + setup + f'{receiver}.Выполнить("А = ;");\nКонецПроцедуры'
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual([q["status"] for q in report["queries"]], ["passed"])
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 ("receiver", receiver, 5 if setup else 4, 1))

    def test_join_of_aliases_distinguishes_a_new_write_from_an_unrelated_branch(self):
        prefix = FIRST_CALL + 'К = Фабрика(); Копия = К;\n'
        call = '\nК.Выполнить("А = ;");'
        self.analyze(prefix + 'Если Ф Тогда Д = Копия; КонецЕсли;' + call, module=True)
        for choice in ("Если Ф Тогда К = Копия; КонецЕсли;",
                       "Если Ф Тогда К = Копия; ИначеЕсли Г Тогда К = К; Иначе К = Копия; КонецЕсли;"):
            with self.subTest(choice=choice):
                issue, = self.analyze(prefix + choice + call, "blocked", module=True)["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("receiver", 5, 1))

    def test_join_of_copies_preserves_known_type_and_literal(self):
        for value, action, count in (("З", f'К.Выполнить("{SOURCE}");', 2),
                                     ('СоздатьОбъект("ТаблицаЗначений")', 'К.Выполнить("А = ;");', 1),
                                     (f'"{SOURCE}"', "З.Выполнить(К);", 2)):
            with self.subTest(value=value):
                prefix = ALIASES.replace("Левый = П;", f"Левый = {value};")
                text = prefix + IF_RECEIVER + "\n" + action + "\nКонецПроцедуры"
                queries = self.analyze(text, module=True)["queries"]
                self.assertEqual(len(queries), count)
                if value.startswith('"'):
                    self.assertEqual(queries[-1]["sources"][0]["declaration"]["line"], 4)

    def check_unknown_receiver(self, prefix, first_call, second_call):
        for setup, receiver, line in (("", "К", second_call), ("Копия = К;\n", "Копия", second_call+1)):
            for argument in ('"Р = Регистр.Запасы.Количество;" + Х', '"Р = Регистр.Запасы.Ошб;"', '"А = ;"'):
                with self.subTest(receiver=receiver, argument=argument):
                    text = prefix + setup + f'{receiver}.Выполнить({argument});\nКонецПроцедуры'
                    report = self.analyze(text, "blocked", module=True)
                    first, = report["queries"]
                    self.assertEqual((first["status"], first["complete"], first["call"]["line"]),
                                     ("passed", True, first_call))
                    issue, = report["diagnostics"]
                    self.assertEqual((issue["rule"], issue["limit"], issue["text"], issue["line"], issue["column"]),
                                     ("receiver", True, receiver, line, 1))
                    self.assertNotIn("query", issue)

    def test_by_reference_receiver_stays_unknown_until_reassigned(self):
        for receiver in ("Левый", "Правый"):
            with self.subTest(receiver=receiver):
                tail = f'{receiver}.Выполнить("А = ;");\nКонецПроцедуры'
                report = self.analyze(BY_REFERENCE + tail, "blocked", module=True)
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"]), ("receiver", receiver, 10))
                known = self.analyze(BY_REFERENCE + f"{receiver} = З;\n" + tail, "failed", module=True)
                self.assertEqual([q["status"] for q in known["queries"]], ["passed", "failed"])
                self.assertEqual([d["rule"] for d in known["diagnostics"]], ["L7725"])
                other = BY_REFERENCE + f'{receiver} = СоздатьОбъект("ТаблицаЗначений");\n'
                self.assertEqual(len(self.analyze(other + tail, module=True)["queries"]), 1)

    def test_by_reference_text_distinguishes_arguments_from_copies(self):
        tail = IF_RECEIVER + "\nЗ.Выполнить(К);\nКонецПроцедуры"
        result = self.analyze(BY_REFERENCE + tail, "blocked", module=True)
        issue, = result["diagnostics"]
        self.assertEqual((issue["rule"], issue["query"], issue["text"]), ("dynamic", 2, "КонецЕсли"))
        self.assertEqual(issue["alternatives"], [dict(text="Левый", line=9, column=11),
                                                dict(text="Правый", line=9, column=18)])
        copied = self.analyze(BY_REFERENCE + "Правый = Левый;\n" + tail, "blocked", module=True)
        single, = copied["diagnostics"]
        self.assertEqual((single["rule"], single["text"], single["line"]), ("dynamic", "Настроить", 9))
        self.assertNotIn("alternatives", single)

    def test_if_join_distinguishes_known_receivers_and_unrelated_assignment(self):
        prefix = FIRST_CALL + 'Таб = СоздатьОбъект("ТаблицаЗначений");\n'
        for setup in ('Если Ф Тогда К = Таб; Иначе К = СоздатьОбъект("СписокЗначений"); КонецЕсли;',
                      'Если Ф Тогда К = "А"; Иначе К = "Б"; КонецЕсли;',
                      'К = Фабрика(); Если Ф Тогда Д = Левый; Иначе Д = Правый; КонецЕсли;',
                      IF_RECEIVER + " К = Таб;"):
            with self.subTest(setup=setup):
                report = self.analyze(prefix + setup + '\nК.Выполнить("А = ;");', module=True)
                self.assertEqual(len(report["queries"]), 1)
        text = prefix + 'Если Ф Тогда К = З; Иначе К = CreateObject("Query"); КонецЕсли;\nК.Execute("А = ;");'
        report = self.analyze(text, "failed", module=True)
        self.assertEqual([q["status"] for q in report["queries"]], ["passed", "failed"])
        self.assertEqual([d["rule"] for d in report["diagnostics"]], ["L7725"])

    def test_conditional_receiver_after_flow_join_and_unrelated_objects(self):
        prefix = FIRST_CALL + 'Таб = СоздатьОбъект("ТаблицаЗначений");\n'
        for expression in ("Фабрика()", "Объект.Поле", "?(Ф, Таб, Таб)", '?(Ф, "А", "Б")'):
            with self.subTest(expression=expression):
                text = prefix + f'К = {expression}; Копия = К; Копия.Выполнить("А = ;");'
                self.assertEqual(len(self.analyze(text, module=True)["queries"]), 1)
        for setup in ("Если Ф Тогда Копия = К; КонецЕсли;", "Копия = К; Смена(Копия);",
                      "Копия = ?(Ф, К, К);"):
            with self.subTest(setup=setup):
                text = prefix + f'К = ?(Ф, Левый, Правый);\n{setup}\nКопия.Выполнить("А = ;");'
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual(len(report["queries"]), 1)
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"]), ("receiver", "Копия", 6))

    def test_dynamic_insert_preserves_fragments_without_guessing(self):
        text = CREATE + 'Т = "' + SOURCE + ' Имя = " + Хвост + "; Б = ;";\nЗ.Выполнить(Т);'
        report = self.analyze(text, "blocked", module=True, expected=("ВыбСклад",))
        issue, = report["diagnostics"]
        self.assertEqual((issue["rule"], issue["line"], issue["column"]),
                         ("dynamic", 2, text.splitlines()[1].index("Хвост") + 1))
        q, = report["queries"]
        self.assertFalse(q["complete"])
        self.assertEqual([s["variable"] for s in q["sources"]], ["Склад"])
        self.assertEqual(q["fragments"][-1]["value"], "; Б = ;")
        self.assertIsNone(q["filters"][0]["in_filter"])

    def test_partial_filter_name_may_be_declared_in_the_tail(self):
        def check(operand, tail, status, used):
            text = CREATE + f'З.Выполнить("{SOURCE}\n|Условие(Склад = {operand});" + {tail});'
            report = self.analyze(text, status, module=True, expected="ВыбСклад")
            query, = report["queries"]
            self.assertIs(query["filters"][0]["in_filter"], used)
            self.assertEqual(query["conditions"][0]["parameters"], ["ВыбСклад"] if used else [])
            return report

        partial = check("ВыбСклад", "Вставка", "blocked", None)
        self.assertEqual([d["rule"] for d in partial["diagnostics"]], ["dynamic"])
        param, = partial["queries"][0]["parameters"]
        self.assertEqual((param["text"], param["line"], param["column"]), ("ВыбСклад", 3, 18))
        self.assertIsNone(param["in_filter"])
        check("ВыбСклад", '""', "passed", True)
        declared = check("ВыбСклад", '"выбСКЛАД = Документ.Приход.Склад;"', "failed", False)
        self.assertEqual([d["rule"] for d in declared["diagnostics"]], ["missing_filter"])
        self.assertEqual(declared["queries"][0]["parameters"], [])
        check("&ВыбСклад", "Вставка", "blocked", True)

    def test_incomplete_condition_does_not_confirm_filter(self):
        broken = SOURCE + "Условие(Склад = ВыбСклад И);"
        report = self.analyze(broken, "blocked", expected="ВыбСклад")
        query, = report["queries"]
        self.assertIsNone(query["parameters"][0]["in_filter"])
        self.assertIsNone(query["filters"][0]["in_filter"])
        self.assertEqual(query["conditions"][0]["parameters"], [])
        self.assertEqual([d["rule"] for d in report["diagnostics"]], ["unsupported"])
        mixed = self.analyze(broken + "Условие(Склад = ВыбСклад);", "blocked", expected="ВыбСклад")
        self.assertIs(mixed["queries"][0]["filters"][0]["in_filter"], True)

    def test_lexical_stop_leaves_implicit_filter_unconfirmed(self):
        for quote, value in (('"', 'Текст'), ("'", '01.01.2026')):
            with self.subTest(quote=quote):
                text = BROKEN_FILTER.replace('"Текст', quote + value)
                report = self.analyze(text, "blocked", expected="ВыбСклад")
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 ("unsupported", quote, 3, 23))
                query, = report["queries"]
                self.assertFalse(query["complete"])
                self.assertEqual([s["variable"] for s in query["sources"]], ["Склад"])
                self.assertTrue(query["references"][0]["resolved"])
                param, = query["parameters"]
                self.assertEqual((param["name"], param["line"], param["column"]), ("ВыбСклад", 2, 17))
                self.assertIsNone(param["in_filter"])
                self.assertIsNone(query["filters"][0]["in_filter"])
                self.assertEqual(query["conditions"][0]["parameters"], [])

                fixed = text.replace(quote + value, quote + value + quote)
                checked = self.analyze(fixed, "failed", expected="ВыбСклад")
                self.assertEqual([d["rule"] for d in checked["diagnostics"]], ["missing_filter"])
                self.assertIs(checked["queries"][0]["filters"][0]["in_filter"], False)
                self.assertEqual(checked["queries"][0]["parameters"], [])
                self.assertEqual(checked["queries"][0]["references"][1]["declaration"]["line"], 4)

    def test_lexical_stop_in_module_keeps_explicit_filter_and_coordinates(self):
        for name, used in (("ВыбСклад", None), ("&ВыбСклад", True)):
            with self.subTest(name=name):
                query = BROKEN_FILTER.replace("ВыбСклад", name, 1)
                literal = query.replace('"', '""').replace("\n", "\n  |")
                report = self.analyze(CREATE + f'З.Выполнить("{literal}");', "blocked",
                                      module=True, expected="ВыбСклад")
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("unsupported", 4, 26))
                q, = report["queries"]
                self.assertIs(q["parameters"][0]["in_filter"], used)
                self.assertIs(q["filters"][0]["in_filter"], used)
                self.assertEqual(q["conditions"][0]["parameters"], ["ВыбСклад"] if used else [])

    def test_unclosed_string_starts_before_all_escaped_quotes(self):
        for body in ('А ""Б"" В', '""', 'А """"', 'А ""; Ложно = ; // "" Б'):
            query = OPEN_STRING.replace('А ""Б"" В', body)
            for module, line, column in ((False, 2, 23), (True, 3, 24)):
                with self.subTest(body=body, module=module):
                    text = literal_call(query) if module else query
                    report = self.analyze(text, "blocked", module=module)
                    issue, = report["diagnostics"]
                    self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                     ("unsupported", '"', line, column))
                    q, = report["queries"]
                    self.assertFalse(q["complete"])
                    self.assertTrue(q["sources"][0]["resolved"])
                    self.assertEqual(q["conditions"], [])
                    fixed = query[:-2] + '");'
                    checked = self.analyze(literal_call(fixed) if module else fixed, module=module)
                    self.assertEqual(checked["queries"][0]["conditions"][0]["text"], fixed.splitlines()[1][:-1])

    def test_unclosed_string_split_across_literals_preserves_opening_site(self):
        text = literal_call(OPEN_STRING).replace('А """"Б', 'А ""' + '" + "' + '""Б')
        issue, = self.analyze(text, "blocked", module=True)["diagnostics"]
        self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("unsupported", 3, 24))
        self.analyze(text.replace(' В);', ' В"");'), module=True)

    def test_missing_separator_after_endif_does_not_reuse_stale_text(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for closing in (END_IF, "If Flag Then Value = 1; EndIf"):
            for assignment, rule, column, status in (("Т = Т + Вставка;", "dynamic", 9, "blocked"),
                                                      ('Т = "А = ;";', "L7725", 8, "failed")):
                with self.subTest(closing=closing, assignment=assignment):
                    tail = '\n' + assignment + '\nЗ.Выполнить(Т);'
                    report = self.analyze(prefix + closing + tail, "blocked", module=True)
                    q, = report["queries"]
                    self.assertEqual((q["status"], q["complete"]), ("blocked", False))
                    self.assertEqual(q["fragments"][-1]["line"], 4)
                    self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                     [("L7719", 3, 30), (rule, 4, column)])
                    fixed = self.analyze(prefix + closing + ";" + tail, status, module=True)
                    self.assertEqual([d["rule"] for d in fixed["diagnostics"]], [rule])
                    self.assertEqual(fixed["queries"][0]["fragments"], q["fragments"])

    def test_missing_separator_limits_later_calls_and_recovers_receiver(self):
        for boundary in (" ", " // ;\r\n", "\n\n"):
            with self.subTest(boundary=boundary):
                text = (FIRST_CALL + END_IF + boundary + 'К = З;\nК.Выполнить("А = ;");\n'
                        'З.Выполнить("Склад = Регистр.Запасы.Склад;");')
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual([q["status"] for q in report["queries"]], ["passed", "blocked", "blocked"])
                self.assertEqual([(d["rule"], d.get("query")) for d in report["diagnostics"]],
                                 [("L7719", None), ("L7725", 2)])
                check = text.replace(END_IF, END_IF + ";")
                result = self.analyze(check, "failed", module=True)
                self.assertEqual([q["status"] for q in result["queries"]], ["passed", "failed", "passed"])

    def test_missing_separator_before_call_is_local_to_its_procedure(self):
        good = "Процедура Отчет()\n" + FIRST_CALL + "КонецПроцедуры"
        broken = ("Процедура Проба(Ф)\n" + CREATE + END_IF + "\n"
                  f'З.Выполнить("{SOURCE}");\nКонецПроцедуры')
        report = self.analyze(broken + "\n" + good, "blocked", module=True)
        first, second = report["queries"]
        self.assertEqual((first["status"], second["status"]), ("blocked", "passed"))
        self.assertTrue(first["sources"][0]["resolved"])
        issue, = report["diagnostics"]
        self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("L7719", 3, 30))
        self.analyze(broken.replace(END_IF, END_IF + ";") + "\n" + good, module=True)

    def test_endif_in_members_comments_and_nested_boundaries(self):
        text = (CREATE + f'Т = "{SOURCE}"; // КонецЕсли Т = Вставка;\n'
                'Объект.КонецЕсли("КонецЕсли Т = Вставка;");\n'
                'Если Г Тогда ' + END_IF + '\nИначе ' + END_IF + '\nКонецЕсли;\n'
                'З.Выполнить(Т);')
        self.analyze(text, module=True)

    def test_missing_separator_after_grouped_call_keeps_next_assignment(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for call in (GROUPED_CALL, CHOICE_CALL, "((?(Ф, З, З))).Execute(Т)"):
            for assignment, rule, line, column in (('Т = "А = ;";', "L7725", 4, 8),
                                                   ("Т = Т + Вставка;", "dynamic", 4, 9),
                                                   ("З = П;", "receiver", 5, 1)):
                with self.subTest(call=call, assignment=assignment):
                    tail = " // ;\r\n" + assignment + "\nЗ.Выполнить(Т);"
                    report = self.analyze(prefix + call + tail, "blocked", module=True)
                    self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                     [("L7719", 3, len(call)+1), (rule, line, column)])
                    self.assertEqual([q["status"] for q in report["queries"]],
                                     ["passed"] if rule == "receiver" else ["passed", "blocked"])
                    fixed = self.analyze(prefix + call + ";" + tail,
                                         "failed" if rule == "L7725" else "blocked", module=True)
                    self.assertEqual(report["diagnostics"][1:], fixed["diagnostics"])
                    self.assertEqual([q["fragments"] for q in report["queries"]],
                                     [q["fragments"] for q in fixed["queries"]])

    def test_missing_separator_before_grouped_call_ends_previous_rhs(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for call in (GROUPED_CALL, CHOICE_CALL, "((З)).Execute(Т)"):
            for assignment, rule, column in (('Т = "А = ;"', "L7725", 8),
                                              ("Т = Т + (Вставка)", "dynamic", 10),
                                              ('Т = "// А\n  |Б = ;"', "L7725", 6)):
                with self.subTest(call=call, assignment=assignment):
                    tail = "\n" + call + ";"
                    report = self.analyze(prefix + assignment + tail, "blocked", module=True)
                    end = assignment.splitlines()[-1]
                    line = 3 + assignment.count("\n")
                    self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                     [("L7719", line, len(end)+1), (rule, line, column)])
                    query, = report["queries"]
                    self.assertFalse(query["complete"])
                    fixed = self.analyze(prefix + assignment + ";" + tail,
                                         "failed" if rule == "L7725" else "blocked", module=True)
                    self.assertEqual(query["fragments"], fixed["queries"][0]["fragments"])
                    self.assertEqual(report["diagnostics"][1:], fixed["diagnostics"])

    def test_grouped_call_boundary_keeps_new_receiver_type(self):
        setup = CREATE + 'К = СоздатьОбъект("ТаблицаЗначений");\n'
        for receiver in ("(З)", "?(Ф, З, З)"):
            first = f'{receiver}.Выполнить("{SOURCE}")'
            for before, after in ((first, 'К = З;\nК.Выполнить("А = ;");'),
                                  (first + ";\nК = З", '?(Ф, К, К).Выполнить("А = ;");')):
                with self.subTest(before=before, after=after):
                    report = self.analyze(setup + before + "\n" + after, "blocked", module=True)
                    self.assertEqual([(q["call"]["line"], q["status"]) for q in report["queries"]],
                                     [(3, "passed"), (5, "blocked")])
                    self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                     [("L7719", 3 + before.count("\n"), len(before.splitlines()[-1])+1),
                                      ("L7725", 5, after.splitlines()[-1].index("=")+1)])
                    fixed = self.analyze(setup + before + ";\n" + after, "failed", module=True)
                    self.assertEqual(report["diagnostics"][1:], fixed["diagnostics"])
                    self.assertEqual([q["status"] for q in fixed["queries"]], ["passed", "failed"])

    def test_consecutive_missing_boundaries_around_calls(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        text = prefix + GROUPED_CALL + ' Т = "А = ;" ' + CHOICE_CALL + '\nТ = Т + Х;\nЗ.Выполнить(Т);'
        report = self.analyze(text, "blocked", module=True)
        self.assertEqual([q["status"] for q in report["queries"]], ["passed", "blocked", "blocked"])
        self.assertEqual([d["column"] for d in report["diagnostics"] if d["rule"] == "L7719"],
                         [len(GROUPED_CALL)+1, text.splitlines()[2].index("?"), len(text.splitlines()[2])+1])
        self.assertEqual([(d["rule"], d["query"]) for d in report["diagnostics"] if "query" in d],
                         [("L7725", 2), ("dynamic", 3), ("L7725", 3)])

    def test_ambiguous_call_after_rhs_name_cannot_pass(self):
        for assignment in ("К = З", "Т = Т + Х", "З = П", "К = Объект.Поле"):
            with self.subTest(assignment=assignment):
                text = FIRST_CALL + assignment + '\n(З).Выполнить("А = ;");'
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual([q["status"] for q in report["queries"]], ["passed"])
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("unsupported", 4, 1))

    def test_missing_separator_before_choice_keeps_last_name_in_assignment(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for assignment, issue in (("Т = Т + Вставка", ("dynamic", 3, 9)), ("З = П", ("receiver", 4, 1))):
            with self.subTest(assignment=assignment):
                text = prefix + assignment + "\n" + CHOICE_CALL + ";"
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                 [("L7719", 3, len(assignment)+1), issue])
                self.assertEqual(len(report["queries"]), 1 if issue[0] == "dynamic" else 0)

    def test_keyword_member_ends_assignment_before_query_call(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for keyword in sorted(lint77.STATEMENT_START):
            for call in (CHOICE_CALL, "?(Ф, (З), З).Execute(Т)", "З.Выполнить(Т)"):
                for lhs, issue in (("Т = Т + ", ("dynamic", 3, 9)), ("З = ", ("receiver", 4, 1))):
                    assignment = lhs + "Объект." + keyword.capitalize()
                    with self.subTest(assignment=assignment, call=call):
                        tail = "\n" + call + ";"
                        report = self.analyze(prefix + assignment + tail, "blocked", module=True)
                        fixed = self.analyze(prefix + assignment + ";" + tail, "blocked", module=True)
                        self.assertEqual([(d["rule"], d["line"], d["column"]) for d in report["diagnostics"]],
                                         [("L7719", 3, len(assignment)+1), issue])
                        self.assertEqual(report["diagnostics"][1:], fixed["diagnostics"])
                        self.assertEqual(report["queries"], fixed["queries"])
                        if issue[0] == "dynamic":
                            query, = report["queries"]
                            self.assertFalse(query["complete"])
                            literal, gap = query["fragments"]
                            self.assertEqual((literal["value"], gap["text"]), (SOURCE, "Объект"))
                        else:
                            self.assertEqual(report["queries"], [])

    def test_grouped_call_after_keyword_member_needs_explicit_boundary(self):
        for keyword in sorted(lint77.STATEMENT_START):
            prefix = FIRST_CALL + "К = Объект." + keyword.capitalize()
            for receiver in ("(З)", "((З))", "(?(Ф, З, З))"):
                with self.subTest(keyword=keyword, receiver=receiver):
                    tail = f'\n{receiver}.Выполнить("А = ;");'
                    report = self.analyze(prefix + tail, "blocked", module=True)
                    issue, = report["diagnostics"]
                    self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("unsupported", 4, 1))
                    fixed = self.analyze(prefix + ";" + tail, "failed", module=True)
                    first, second = fixed["queries"]
                    self.assertEqual(report["queries"], [first])
                    self.assertEqual((first["status"], second["status"]), ("passed", "failed"))
                    issue, = fixed["diagnostics"]
                    self.assertEqual((issue["rule"], issue["query"], issue["line"], issue["column"]),
                                     ("L7725", 2, 4, tail.splitlines()[1].index("=")+1))

    def test_statement_keywords_outside_members_keep_their_role(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        text = (prefix + "Если Объект.Цикл Тогда\n" + CHOICE_CALL + ";\n"
                "Иначе\n" + GROUPED_CALL + ";\nКонецЕсли;")
        report = self.analyze(text, module=True)
        self.assertEqual([q["call"]["line"] for q in report["queries"]], [4, 6])

    def test_only_builtin_constructor_can_ignore_space_before_grouped_call(self):
        tail = '\n(З).Выполнить("А = ;");'
        shadow = "Функция CreateObject(Х)\nВозврат Х;\nКонецФункции\n"
        for prefix in (FIRST_CALL + "К = Объект.СоздатьОбъект", shadow + FIRST_CALL + "К = CreateObject"):
            with self.subTest(prefix=prefix):
                report = self.analyze(prefix + tail, "blocked", module=True)
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]),
                                 ("unsupported", prefix.count("\n")+2, 1))
        text = CREATE + f'Вид = "Запрос"; Х = CreateObject\n(Вид).Выполнить("{SOURCE}");'
        self.analyze(text, module=True)

    def test_missing_separator_after_return_does_not_make_call_reachable(self):
        prefix = "Функция Проверка()\n" + FIRST_CALL + "Возврат 1"
        for call in (GROUPED_CALL, CHOICE_CALL):
            with self.subTest(call=call):
                tail = "\n" + call + ";\nКонецФункции"
                report = self.analyze(prefix + tail, "blocked", module=True)
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["line"], issue["column"]), ("L7719", 4, 10))
                self.assertEqual([q["status"] for q in report["queries"]], ["passed"])
                fixed = self.analyze(prefix + ";" + tail, module=True)
                self.assertEqual(fixed["queries"], report["queries"])

    def test_grouped_calls_inside_expressions_do_not_start_statements(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        body = ('Если (Ф = 1) И (З).Выполнить(Т) Тогда\n'
                '    Х = ?(Ф, (З).Выполнить(Т), 0);\n'
                'Иначе Х =\n    ?(Ф, З, З).Выполнить(Т); КонецЕсли;\n'
                'Х = Фабрика(З).Выполнить("А = ;"); // (З).Выполнить(Т) Т = Х;')
        report = self.analyze(prefix + body, module=True)
        self.assertEqual([q["call"]["line"] for q in report["queries"]], [3, 4, 6])

    def test_divergent_branches_retain_common_prefix(self):
        text = CREATE + f'Т = "{SOURCE}";\n' + """Если Флаг Тогда
Т = Т + "Условие (Склад = П);";
Иначе
Т = Т + "Группировка Склад;";
КонецЕсли;
З.Выполнить(Т);"""
        report = self.analyze(text, "blocked", module=True)
        issue, = report["diagnostics"]
        self.assertEqual(issue["rule"], "dynamic")
        self.assertEqual([v["line"] for v in issue["alternatives"]], [4, 6])
        q, = report["queries"]
        self.assertEqual(len(q["sources"]), 1)
        self.assertEqual(q["conditions"], [])
        self.assertEqual(q["groupings"], [])

    def test_one_branch_and_by_reference_call(self):
        for middle in ('Если Флаг Тогда Т = "' + SOURCE + '"; КонецЕсли;',
                       'Т = "' + SOURCE + '"; ЗаменитьТекст((Т));',
                       'Т = "' + SOURCE + '"; ЗаменитьТекст(Т);'):
            with self.subTest(middle=middle):
                report = self.analyze(CREATE + middle + "\nЗ.Выполнить(Т);", "blocked", module=True)
                self.assertEqual(report["diagnostics"][0]["rule"], "dynamic")

    def test_nested_by_reference_call_precedes_query_argument_resolution(self):
        prefix = ('Функция Смена(Арг)\nАрг = "Б = ;";\nВозврат 1;\nКонецФункции\n'
                  + CREATE + f'Т = "{SOURCE}";\n')
        text = (prefix + 'З.Выполнить(?(Смена(Т), Т, Т));\nЗ.Выполнить(Т);\n'
                + f'Т = "{SOURCE}";\nЗ.Выполнить(Т);')
        report = self.analyze(text, "blocked", module=True)
        self.assertEqual([q["status"] for q in report["queries"]], ["blocked", "blocked", "passed"])
        self.assertEqual([(d["query"], d["rule"], d["text"], d["line"], d["column"])
                          for d in report["diagnostics"]],
                         [(1, "dynamic", "Смена", 7, 15), (2, "dynamic", "Смена", 7, 15)])
        self.assertEqual(report["queries"][0]["sources"], [])
        self.analyze(prefix + 'З.Выполнить(?(Смена(У), Т, Т));', module=True)

    def test_keyword_member_can_change_an_argument_by_reference(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for snippet in ("Объект.Если(Т); З.Выполнить(Т);",
                        "З.Выполнить(?(Объект.Если(Т), Т, Т));",
                        "Объект.Then((Т)); З.Выполнить(Т);"):
            with self.subTest(snippet=snippet):
                report = self.analyze(prefix + snippet, "blocked", module=True)
                issue, = report["diagnostics"]
                method = snippet.split("Объект.")[1].split("(")[0]
                self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 ("dynamic", method, 3, snippet.index(method) + 1))
                self.assertEqual(report["queries"][0]["sources"], [])
        self.analyze(prefix + "Если (Т) Тогда Объект.Если(У); КонецЕсли; З.Выполнить(Т);", module=True)

    def test_conditional_calls_are_independent_in_either_order(self):
        prefix = CREATE + 'Т = "Кол = Регистр.Запасы.Ошб;";\n'
        for args in ("Флаг, Смена(Т), З.Выполнить(Т)", "Не Флаг, З.Выполнить(Т), Смена(Т)",
                     "Флаг, Смена(Т), ?(Другой, Смена(Т), З.Выполнить(Т))"):
            with self.subTest(args=args):
                result = self.analyze(prefix + f"Ответ = ?({args});", "failed", module=True, expected="ВыбСклад")
                error, missing = result["diagnostics"]
                self.assertEqual((error["rule"], error["segment"], error["line"], error["column"]),
                                 ("unknown_field", "Ошб", 2, 27))
                self.assertEqual((missing["rule"], missing["parameter"]), ("missing_filter", "ВыбСклад"))
                self.assertIs(result["queries"][0]["filters"][0]["in_filter"], False)

    def test_conditional_effects_before_and_after_the_split(self):
        prefix = CREATE + f'Т = "{SOURCE}";\n'
        for args in ("Ф, Смена(Т), З.Выполнить(Т)", "Ф, З.Выполнить(Т), Смена(Т)",
                     "Ф, Объект.Если(Т), З.Выполнить(Т)"):
            with self.subTest(args=args):
                report = self.analyze(prefix + f"Х = ?({args});\nЗ.Выполнить(Т);", "blocked", module=True)
                self.assertEqual([q["status"] for q in report["queries"]], ["passed", "blocked"])
                issue, = report["diagnostics"]
                self.assertEqual((issue["query"], issue["rule"], issue["text"]), (2, "dynamic", "?"))
        both = self.analyze(prefix + "Х = ?(Смена(Т), З.Выполнить(Т), З.Выполнить(Т));",
                            "blocked", module=True)
        self.assertEqual([(d["query"], d["text"]) for d in both["diagnostics"]], [(1, "Смена"), (2, "Смена")])

    def test_prefix_read_before_a_call_and_unknown_value_after_it(self):
        text = CREATE + f'Т = "{SOURCE}";\nЗ.Выполнить(Т + Дополнить(Т));\nЗ.Выполнить(Т);'
        report = self.analyze(text, "blocked", module=True)
        first, second = report["queries"]
        self.assertTrue(first["sources"][0]["resolved"])
        self.assertEqual(second["sources"], [])
        self.assertEqual([(d["query"], d["text"], d["line"]) for d in report["diagnostics"]],
                         [(1, "Дополнить", 3), (2, "Дополнить", 3)])

    def test_formal_parameters_may_alias_one_another(self):
        text = ("Процедура П(Т, У)\n" + CREATE + f'Т = "{SOURCE}";\nУ = "Б = ;";\n'
                'З.Выполнить(Т);\nКонецПроцедуры\nХ = "";\nП(Х, Х);')
        report = self.analyze(text, "blocked", module=True)
        issue, = report["diagnostics"]
        self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                         ("dynamic", "Т", 3, 1))
        self.assertIn("параметр", issue["message"].casefold())
        self.assertFalse(report["queries"][0]["complete"])
        self.assertEqual(report["queries"][0]["sources"], [])
        self.analyze(text.replace("П(Т, У)", "П(Другой, У)"), module=True)

    def test_conditional_expression_does_not_combine_alternatives(self):
        text = CREATE + f'Т = "{SOURCE}";\n' + 'З.Выполнить(?(Ф, Т + "А = ;", Т + "Б = ;"));'
        report = self.analyze(text, "blocked", module=True)
        issue, first, second = report["diagnostics"]
        self.assertEqual((issue["rule"], issue["text"]), ("dynamic", "?"))
        self.assertEqual([v["text"] for v in issue["alternatives"]], ['"А = ;"', '"Б = ;"'])
        self.assertEqual([(d["rule"], d["line"], d["column"]) for d in (first, second)],
                         [("L7725", 3, i+1) for i, ch in enumerate(text.splitlines()[2]) if ch == "="])
        self.assertEqual([s["variable"] for s in report["queries"][0]["sources"]], ["Склад"])

    def test_malformed_conditional_cannot_confirm_text(self):
        for arg in ("?(, Т, Т)", "?((), Т, Т)", "?((()), Т, Т)", "?(Не (), Т, Т)", "?[Ф, Т, Т]",
                    "?(?((), 1, 0), Т, Т)"):
            with self.subTest(arg=arg):
                text = CREATE + f'Т = "{SOURCE}"; З.Выполнить({arg});'
                issue, = self.analyze(text, "blocked", module=True)["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"]), ("dynamic", "?"))
                self.assertEqual(issue["column"], text.splitlines()[1].rindex("?") + 1)
        self.analyze(CREATE + f'Т = "{SOURCE}"; З.Выполнить(?(((Флаг)), Т, Т));', module=True)

    def test_empty_condition_around_a_query_limits_only_that_call(self):
        for condition, column in (("()", 9), ("?((), 1, 0)", 11)):
            with self.subTest(condition=condition):
                text = (CREATE + f'Т = "{SOURCE}";\nОтвет = ?({condition}, З.Выполнить(Т), 0);\n'
                        'З.Выполнить(Т);')
                report = self.analyze(text, "blocked", module=True)
                first, second = report["queries"]
                self.assertEqual((first["status"], second["status"]), ("blocked", "passed"))
                self.assertTrue(first["sources"][0]["resolved"])
                issue, = report["diagnostics"]
                self.assertEqual((issue["rule"], issue["text"], issue["line"], issue["column"]),
                                 ("unsupported", "?", 3, column))

    def test_return_expression_repeated_calls_and_loop_after_call(self):
        body = (f'Т = "{SOURCE}";\nЗ.Выполнить(Т);\n'
                'Если Флаг Тогда Возврат З.Выполнить(Т); КонецЕсли;\n'
                'З.Выполнить(Т); Пока Флаг Цикл Изменить(Т); КонецЦикла;')
        text = "Функция Проба(Флаг)\n" + CREATE + body + "\nКонецФункции"
        report = self.analyze(text, module=True)
        self.assertEqual([q["call"]["line"] for q in report["queries"]], [4, 5, 6])

    def test_lost_receiver_and_unsupported_control_flow(self):
        for middle, rule in (("Изменить(З);", "receiver"),
                             ("З = Фабрика();", "receiver"), ("З = ПолученныйОбъект;", "receiver"),
                             ("Если Ф Тогда З = 0; КонецЕсли;", "receiver"),
                             ("Пока Ф Цикл Изменить(Т); КонецЦикла;", "control_flow")):
            with self.subTest(middle=middle):
                text = CREATE + f'Т = "{SOURCE}"; З.Выполнить(Т);\n{middle}\nЗ.Выполнить(Т);'
                report = self.analyze(text, "blocked", module=True)
                self.assertEqual(report["diagnostics"][0]["rule"], rule)
                self.assertEqual(len(report["queries"]), 1)
                self.assertTrue(report["queries"][0]["sources"][0]["resolved"])

    def test_unreachable_assignment_does_not_change_text(self):
        text = ("Процедура П(Ф)\n" + CREATE + 'Если Ф Тогда Т = Х; Возврат; Иначе\n'
                f'Т = "{SOURCE}"; КонецЕсли; З.Выполнить(Т);\nКонецПроцедуры')
        q, = self.analyze(text, module=True)["queries"]
        self.assertEqual(q["sources"][0]["declaration"]["line"], 4)

    def test_supported_functions_and_direct_field_in_argument(self):
        for name in ("Сумма", "Минимум", "Максимум", "НачОст", "КонОст", "Приход", "Расход"):
            with self.subTest(name=name):
                query = SOURCE + f" Функция Итог = {name}(Регистр.Запасы.Количество);"
                q, = self.analyze(query)["queries"]
                self.assertEqual(q["functions"][0]["name"], name)
                self.assertEqual(q["fields"][-1]["usage"], "function")
                self.assertTrue(q["references"][0]["resolved"])

    def test_mixed_static_and_incomplete_calls(self):
        text = (CREATE + 'З.Выполнить("Имя = " + Х);\n'
                f'З.Выполнить("{SOURCE} Условие(Склад = П);");')
        report = self.analyze(text, "blocked", module=True, expected="П")
        self.assertEqual([q["status"] for q in report["queries"]], ["blocked", "passed"])
        self.assertEqual([d["query"] for d in report["diagnostics"]], [1])

    def test_skipped_call_does_not_hide_an_independent_missing_filter(self):
        first = "Процедура Первая()\n" + CREATE + f'З.Выполнить("{SOURCE}");\nКонецПроцедуры\n'
        known = self.analyze(first, "failed", module=True, expected="ВыбСклад")
        for body, reason in (("Пока Ф Цикл З.Выполнить(Т); КонецЦикла;", "control_flow"),
                             ("Изменить(З); З.Выполнить(Т);", "receiver")):
            with self.subTest(reason=reason):
                second = "Процедура Вторая()\n" + CREATE + body + "\nКонецПроцедуры"
                report = self.analyze(first + second, "blocked", module=True, expected="ВыбСклад")
                self.assertEqual(report["queries"], known["queries"])
                self.assertIs(report["queries"][0]["filters"][0]["in_filter"], False)
                self.assertCountEqual([(d["rule"], d.get("query")) for d in report["diagnostics"]],
                                      [(reason, None), ("missing_filter", 1)])

    def test_module_syntax_diagnostic_is_local_to_the_procedure(self):
        good = "Процедура Отчет()\n" + CREATE + f'З.Выполнить("{SOURCE}");\nКонецПроцедуры\n'
        broken = good.replace("Отчет()", "Другая()\nХ = (1;")
        for text, index in ((good + broken, 0), (broken + good, 1)):
            with self.subTest(index=index):
                report = self.analyze(text, "blocked", module=True, expected="ВыбСклад")
                self.assertEqual(report["queries"][index]["status"], "failed")
                self.assertEqual(report["queries"][1-index]["status"], "blocked")
                self.assertCountEqual([(d["rule"], d.get("query")) for d in report["diagnostics"]],
                                      [("L7702", None), ("missing_filter", index+1)])

    def test_shared_module_variable_is_not_a_local_literal(self):
        text = ('Перем Т;\nПроцедура Сброс()\nТ = НовоеЗначение;\nКонецПроцедуры\n'
                'Процедура Отчет()\n' + CREATE + f'Т = "{SOURCE}";\nСброс();\n'
                'З.Выполнить(Т);\nКонецПроцедуры')
        issue, = self.analyze(text, "blocked", module=True)["diagnostics"]
        self.assertEqual((issue["rule"], issue["text"], issue["line"]), ("dynamic", "Т", 7))
        self.analyze(text.replace("Перем Т;", ""), module=True)

    def test_cli_uses_utf8_even_with_legacy_console_encoding(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "1Cv7.MD"
            path.write_bytes(synthetic_md())
            args = [sys.executable, "-B", "-m", "harness77.query77", "--metadata", str(path)]
            env = dict(os.environ, PYTHONIOENCODING="cp1251")
            good = subprocess.run(args, input=SAMPLE.encode("utf-8-sig"), capture_output=True, timeout=30, env=env)
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertEqual(json.loads(good.stdout.decode("utf-8")), query77.analyze(SAMPLE, path))
            run = subprocess.run(args, input=SAMPLE.encode("cp1251"), capture_output=True, timeout=30, env=env)
            self.assertEqual(run.returncode, 2, run.stderr)
            report = json.loads(run.stdout)
            self.assertEqual((report["status"], report["complete"], report["queries"]), ("blocked", False, []))
            self.assertEqual(report["diagnostics"][0]["rule"], "encoding")

    def test_module_interface_matches_function(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "1Cv7.MD"
            original = synthetic_md()
            path.write_bytes(original)
            literal = SAMPLE.replace("\n", "\n  |")
            first = CREATE + f'З.Выполнить("{literal}");\n'
            for text, module, code in ((SAMPLE, False, 0), (SAMPLE.replace("Количество", "Описка"), False, 1),
                                       (SAMPLE.replace("ВыбСклад", "Другой"), False, 1),
                                       (BROKEN_FILTER, False, 2),
                                       (OPEN_STRING, False, 2), (literal_call(OPEN_STRING), True, 2),
                                       (ALIASES + IF_RECEIVER + '\nК.Выполнить("А = ;");\nКонецПроцедуры', True, 2),
                                       (first + END_IF + '\nТ = "А = ;"; З.Выполнить(Т);', True, 2),
                                       (CREATE + f'Т = "{literal}";\n' + GROUPED_CALL
                                        + '\nТ = "А = ;";\nЗ.Выполнить(Т);', True, 2),
                                       (first + 'Т = "А = ;"\n' + CHOICE_CALL + ";", True, 2),
                                       (CREATE + f'Т = "{literal}";\nТ = Т + Объект.Цикл\n'
                                        + CHOICE_CALL + ";", True, 2),
                                       (first + 'К = Объект.Then\n(З).Execute("А = ;");', True, 2),
                                       (first + IF_RECEIVER + '\nК.Выполнить("А = ;");', True, 2),
                                       (BY_REFERENCE + IF_RECEIVER + '\nК.Выполнить("А = ;");\nКонецПроцедуры',
                                        True, 2),
                                       (CREATE + f'Т = "{literal}"; З.Выполнить(Т);', True, 0),
                                       (CREATE + f'Т = "{literal}"; З.Выполнить(?(Смена(Т), Т, Т));', True, 2),
                                       (CREATE + f'Т = "{literal}"; Объект.Если(Т); З.Выполнить(Т);', True, 2),
                                       (CREATE + f'Т = "{literal}"; З.Выполнить(?((), Т, Т));', True, 2),
                                       (CREATE + f'Т = "{literal}"; Х = ?(Ф, Смена(Т), З.Выполнить(Т));', True, 0),
                                       (CREATE + f'З.Выполнить("{literal}" + Вставка);', True, 2),
                                       (first + 'З = СоздатьОбъект(("Запрос")); З.Выполнить("А = Регистр.Запасы.Ошб;");',
                                        True, 1),
                                       (first + 'З = СоздатьОбъект("Зап" + "рос"); З.Выполнить("А = " + Х);', True, 2),
                                       (first + f'?(Ф, З, З).Выполнить("{literal}");', True, 0),
                                       (first + '?(Ф, З, З).Выполнить("Р = Регистр.Запасы.Ошб;");', True, 1),
                                       (first + '?(Ф, З, З).Выполнить("Р = Регистр.Запасы.Количество;" + Х);', True, 2),
                                       (first + '?(Ф, З, З).Выполнить("А = ;");', True, 1),
                                       (first + 'К = ?(Ф, Левый, Правый); К.Выполнить("А = " + Х);', True, 2),
                                       (first + 'К = ?((), З, З); Копия = К; Копия.Execute("А = ;");', True, 2),
                                       (EMPTY_BRANCHES, True, 2),
                                       (CREATE + f'З.Выполнить("{SOURCE}" + Вставка);', True, 2)):
                with self.subTest(text=text):
                    args = [sys.executable, "-B", "-X", "utf8", "-m", "harness77.query77",
                            "--metadata", str(path), "--expect-filter", "ВыбСклад"]
                    args += ["--module"] if module else ["--text", text]
                    run = subprocess.run(args, input=text if module else "", capture_output=True,
                                         encoding="utf-8", timeout=30)
                    self.assertEqual(run.returncode, code, run.stderr)
                    self.assertEqual(json.loads(run.stdout), query77.analyze(
                        text, path, module=module, expect_filter=("ВыбСклад",)))
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
