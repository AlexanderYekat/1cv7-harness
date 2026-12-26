"""Instrumentation for the reviewed retail 9.2 marking project on a disposable copy only.

Keep all metadata, dialog streams, selection and marking handlers. Isolate
the hardware, print and network startup paths. Only the installed DBF copy
with a successfully reorganized, identical metadata stream is eligible.
"""
import hashlib
import re
import time

from . import md77
from .artifacts import sha256
from .basecopy77 import MARKER, MD, LOG
from .metadata77 import Metadata
from .tis77 import require

GLOBAL = "ГлобальныйМодуль.1s"
ITEM = "Справочник/Номенклатура/ФормаЭлемента.1s"
RECEIPT = "Документ/ЧекККМ/Форма.1s"
# Hash of the reviewed set of modules and dialogs. Never run a different project
# in Enterprise on the strength of a successful Configurator import alone.
REVIEWED = "8b8591fc9225428f1af545feb533be1938215ea67eaa1e7e70430a033308de5d"
PROMPT = "Сканируйте марку. Пропуск — Отмена или Esc"
MANUAL = "Отсканируйте марку товара"
CODE = "TEST77CODE1234567890"
DUPLICATE = "Марка не добавлена: марка уже есть в чеке (строка 1)"
EVENTS = "h77-offline.txt"
GROUPS = ("Масла", "Автозапчасти", "Бытовая химия", "Электроника", "Стройматериалы", "Товары для дома")
STEPS = (
    (PROMPT, {"key": "Escape"}), (PROMPT, {"button": "Отмена", "text": "DISCARD"}),
    (MANUAL, {"button": "OK", "text": CODE}), (MANUAL, {"key": "Escape", "text": "DISCARD"}),
    (MANUAL, {"button": "OK", "text": CODE}), (DUPLICATE, {"button": "OK"}),
    (PROMPT, {"button": "Отмена"}), (PROMPT, {"key": "Escape"}),
    (MANUAL, {"button": "OK", "text": CODE}),
    ("Сохранить Документ?", {"button": "Нет"}),
)
TESTS = [*("group-" + str(i) for i in range(1, 7)), "clear", "reselect", "picker-two",
         "cancel", "manual-input", "retry", "duplicate", "manual", "barcode", "ordinary", "return", "old",
         "manual-button"]


def reviewed(data):
    _, metadata, modules, forms = md77._open(data, None)
    fingerprint = hashlib.sha256(metadata.stream)
    files = [(m.file, m.raw) for m in modules] + [(f.file, f.payload) for f in forms]
    for name, payload in sorted(files):
        fingerprint.update(name.encode("utf-8") + b"\0" + hashlib.sha256(payload).digest())
    require(fingerprint.hexdigest() == REVIEWED, "для этого проекта нет проверенного автономного сценария")
    return {m.file: m.raw.decode("cp1251").replace("\r\n", "\n") for m in modules}


def before_body(text, name, code, *, stop=True):
    """Insert after local declarations. Even skipped bodies must compile in 1C."""
    start = re.compile(r"(?im)^(?:Процедура|Функция)\s+" + re.escape(name) + r"\s*\([^\n]*$").finditer(text)
    found = [match for match in start if "далее" not in match.group().casefold()]
    require(len(found) == 1, "неоднозначный обработчик " + name)
    pos = found[0].end()
    end = re.search(r"(?im)^Конец(?:Процедуры|Функции)\b", text[pos:])
    require(end, "нет конца обработчика " + name)
    for line in text[pos:pos + end.start()].splitlines(keepends=True):
        value = line.strip()
        if value and not value.startswith("//") and not value.casefold().startswith("перем "):
            break
        pos += len(line)
    if stop:
        if found[0].group().casefold().startswith("функция"):
            require(code.strip().casefold().splitlines()[-1].startswith("возврат "), "нужен возврат " + name)
        else:
            code += "\n    Возврат;"
    return text[:pos] + code + "\n" + text[pos:]


TRACE = '''
Процедура гл77Факт(Этап77, Успех77 = 1) Экспорт
    гл77Протокол.ДобавитьСтроку(Этап77 + "=" + СокрЛП(Успех77));
    гл77Протокол.Записать(КаталогИБ() + "h77-offline.txt");
КонецПроцедуры
'''

START = '''
    гл77Протокол = СоздатьОбъект("Текст");
    гл77Факт("startup");
    Попытка
        глСканерВкл = 0;
        глСканерПрефикс = "";
        глПользователь = ПолучитьПустоеЗначение("Справочник.Пользователи");
        Спр77 = СоздатьОбъект("Справочник.Номенклатура");
        Спр77.ВыбратьЭлементы();
        Пока Спр77.ПолучитьЭлемент() = 1 Цикл
            Если (Спр77.ЭтоГруппа() = 1) ИЛИ (Спр77.ПометкаУдаления() = 1) Тогда
                Продолжить;
            КонецЕсли;
            Ед77 = Спр77.ОсновнаяЕдиница;
            Если (ПустоеЗначение(Ед77) = 1) ИЛИ (Ед77.Владелец <> Спр77.ТекущийЭлемент()) Тогда
                Продолжить;
            КонецЕсли;
            Если ПустоеЗначение(гл77Обычный) = 1 Тогда
                гл77Обычный = Спр77.ТекущийЭлемент();
                Продолжить;
            КонецЕсли;
            ШК77 = СокрЛП(Ед77.ШтрихКод);
            Единицы77 = СоздатьОбъект("Справочник.Единицы");
            Если ПустаяСтрока(ШК77) = 1 Тогда
                ШК77 = "2900000000077";
                Если Единицы77.НайтиПоРеквизиту("ШтрихКод", ШК77, 1) = 0 Тогда
                    Если Единицы77.НайтиЭлемент(Ед77) = 1 Тогда
                        Единицы77.ШтрихКод = ШК77;
                        Единицы77.Записать();
                        гл77Факт("test-barcode");
                    КонецЕсли;
                КонецЕсли;
            КонецЕсли;
            Если (СтрДлина(ШК77) = 13) И (Лев(ШК77, 2) <> "23") Тогда
                Если Единицы77.НайтиПоРеквизиту("ШтрихКод", ШК77, 1) = 1 Тогда
                    Если Единицы77.ТекущийЭлемент() = Ед77 Тогда
                        гл77Товар = Спр77.ТекущийЭлемент();
                        Прервать;
                    КонецЕсли;
                КонецЕсли;
            КонецЕсли;
        КонецЦикла;
        гл77Факт("fixture", 1 - ПустоеЗначение(гл77Товар));
        Если ПустоеЗначение(гл77Товар) = 1 Тогда
            СтатусВозврата(0);
            Возврат;
        КонецЕсли;
        Для Н77 = 1 По 8 Цикл
            гл77Факт("open-" + СокрЛП(Н77));
            ОткрытьФормуМодально(гл77Товар, , 0);
            Чтение77 = СоздатьОбъект("Справочник.Номенклатура");
            Если Чтение77.НайтиЭлемент(гл77Товар) <> 1 Тогда
                гл77Факт("read", 0);
                Прервать;
            КонецЕсли;
            Гр77 = Чтение77.ГруппаМаркировки;
            Если Н77 = 7 Тогда
                гл77Факт("clear", ПустоеЗначение(Гр77));
            ИначеЕсли Н77 = 8 Тогда
                гл77Факт("reselect", ?(Гр77 = Перечисление.ГруппыМаркировки.Масла, 1, 0));
            Иначе
                гл77Факт("group-" + СокрЛП(Н77), ?(Гр77 = Перечисление.ГруппыМаркировки.ЗначениеПоНомеру(Н77), 1, 0));
            КонецЕсли;
        КонецЦикла;
        гл77Факт("receipt");
        ОткрытьФормуМодально("Документ.ЧекККМ");
        гл77Кнопка = 1;
        ОткрытьФормуМодально("Документ.ЧекККМ");
        гл77Кнопка = 0;
        Док77 = СоздатьОбъект("Документ.ЧекККМ");
        Док77.ВыбратьДокументы();
        Если Док77.ПолучитьДокумент() = 1 Тогда
            гл77Старый = 1;
            ОткрытьФормуМодально(Док77.ТекущийДокумент(), , 0);
        КонецЕсли;
        гл77Факт("done");
    Исключение
        гл77Факт("error-" + ОписаниеОшибки(), 0);
    КонецПопытки;
    СтатусВозврата(0);
'''

CHECK = '''
    Попытка
        Если гл77Кнопка = 1 Тогда
            ВидОперации = Перечисление.ВидыОперацийЧекККМ.Чек;
            ЧекПробитККМ = 0;
            НоваяСтрока();
            Номенклатура = гл77Товар;
            Единица = Номенклатура.ОсновнаяЕдиница;
            Количество = 1;
            гл77Факт("button-ready", ?(ПолучитьСтатусПроверкиМарки() = "Нет марки", 1, 0));
            Возврат;
        ИначеЕсли гл77Старый = 1 Тогда
            Форма.ТолькоПросмотр(1);
            Если КоличествоСтрок() > 0 Тогда
                ПолучитьСтрокуПоНомеру(1);
                ПредложитьСканирование();
                гл77Факт("old", 1 - ПродажаДляВводаМарки());
            КонецЕсли;
        Иначе
            ВидОперации = Перечисление.ВидыОперацийЧекККМ.Чек;
            ЧекПробитККМ = 0;
            Т77 = СоздатьОбъект("ТаблицаЗначений");
            Т77.НоваяКолонка("Номенклатура");
            Т77.НоваяКолонка("Единица");
            Т77.НоваяКолонка("Количество");
            Т77.НоваяСтрока();
            Т77.Номенклатура = гл77Товар;
            Т77.Единица = гл77Товар.ОсновнаяЕдиница;
            Т77.Количество = 2;
            Выбор77 = СоздатьОбъект("СписокЗначений");
            Выбор77.Установить("ТаблицаПодбора", Т77);
            Выбор77.Установить("ЦенаВподборе", "");
            Выбор77.Установить("ЕстьВидТМЦ", 0);
            Выбор77.Установить("ТипЦен", 0);
            ОбработкаПодбора(Выбор77, 0);
            гл77Факт("picker-two", ?((КоличествоСтрок() = 2) И (Количество = 1) И (ПустаяСтрока(МаркаBase64) = 1), 1, 0));
            ПолучитьСтрокуПоНомеру(1);
            гл77Факт("cancel", ?((Количество = 1) И (ПолучитьСтатусПроверкиМарки() = "Нет марки") И (ПустаяСтрока(МаркаBase64) = 1), 1, 0));
            ВводСканированиеМарки();
            Марка77 = МаркаBase64;
            гл77Факт("manual-input", ?((ПустаяСтрока(Марка77) = 0) И (ПолучитьСтатусПроверкиМарки() = "Введена"), 1, 0));
            ВводСканированиеМарки();
            гл77Факт("retry", ?(Марка77 = МаркаBase64, 1, 0));
            ПолучитьСтрокуПоНомеру(2);
            ВводСканированиеМарки();
            гл77Факт("duplicate", ПустаяСтрока(МаркаBase64));
            НоваяСтрока();
            Номенклатура = гл77Товар;
            Единица = Номенклатура.ОсновнаяЕдиница;
            Количество = 1;
            ПриИзмененииНоменклатуры();
            гл77Факт("manual", ?((КоличествоСтрок() = 3) И (ПолучитьСтатусПроверкиМарки() = "Нет марки"), 1, 0));
            ОбработкаВнешнегоСобытия("harness77", "BarCodeValue", СокрЛП(Единица.ШтрихКод));
            гл77Факт("barcode", ?((КоличествоСтрок() = 4) И (Номенклатура = гл77Товар) И (Количество = 1) И (ПолучитьСтатусПроверкиМарки() = "Нет марки"), 1, 0));
            НоваяСтрока();
            Номенклатура = гл77Обычный;
            Количество = 1;
            ПредложитьСканирование();
            гл77Факт("ordinary", 1 - НужнаМаркаСтроки());
            Номенклатура = гл77Товар;
            ВидОперации = Перечисление.ВидыОперацийЧекККМ.ЧекНаВозврат;
            ПредложитьСканирование();
            гл77Факт("return", 1 - НужнаМаркаСтроки());
        КонецЕсли;
    Исключение
        гл77Факт("error-" + ОписаниеОшибки(), 0);
    КонецПопытки;
    СтатусВозврата(0);
'''


def instrument(modules):
    variables = ("Товар", "Обычный", "Старый", "Протокол", "Кнопка")
    common = "".join(f"Перем гл77{var} Экспорт;\n" for var in variables) + modules[GLOBAL]
    common = before_body(common, "ПриНачалеРаботыСистемы", START)
    common = before_body(common, "ПриЗавершенииРаботыСистемы", "")
    common = before_body(common, "глСканерПосылкаДанных", "Возврат 0;")
    common = before_body(common, "глЗначениеПоУмолчанию",
                         'Если ИмяРеквизита = "СпособыИспользованияСинхронизацииПоШтрихкодам" Тогда '
                         'Возврат 0; КонецЕсли;', stop=False)
    start = common.index("Процедура ПриНачалеРаботыСистемы(")
    common = common[:start] + TRACE + common[start:]
    item = before_body(modules[ITEM], "ПриОткрытии", "ЗаполнитьГруппыМаркировки();")
    for name in ("ПриЗаписи", "ПриЗакрытии", "ПриВыбореЗакладки"):
        item = before_body(item, name, "")
    receipt = modules[RECEIPT]
    for name in ("ВводНового", "ПриНачалеРедактированияСтроки", "ПриРедактированииНовойСтроки"):
        receipt = before_body(receipt, name, "")
    receipt = before_body(receipt, "ПриЗакрытии", """
        Если гл77Кнопка = 1 Тогда
            гл77Факт("manual-button", ?((ПустаяСтрока(МаркаBase64) = 0) И (ПолучитьСтатусПроверкиМарки() = "Введена"), 1, 0));
        КонецЕсли;
    """)
    receipt = before_body(receipt, "ПриЗаписи", "СтатусВозврата(0);")
    receipt = before_body(receipt, "ВыполнитьПроверкуМаркиАсинхронно", 'гл77Факт("external", 0);\nВозврат "";')
    receipt = before_body(receipt, "ПриОткрытии", CHECK)
    # These handlers are defined later in the original form.
    pos = receipt.index("Процедура ВводСканированиеМарки(")
    receipt = receipt[:pos] + """Процедура ОбработкаПодбора(ВыбЗнач, КонтФормыПодбора) Далее
Процедура ОбработкаВнешнегоСобытия(Источник,Событие,Данные) Далее
Функция ПолучитьСтатусПроверкиМарки() Далее
""" + receipt[pos:]
    result = {GLOBAL: common, ITEM: item, RECEIPT: receipt}
    for name, source in result.items():
        lines = iter(source.splitlines())
        require(all(line in lines for line in modules[name].splitlines()), "потеряны исходные строки " + name)
    return result


def prepare(dest, candidate, report):
    """Replace code only on an already reorganized copy. The entire MD schema stays identical."""
    import os
    require((dest / MARKER).is_file() and report["comparison"]["old_groups_empty"], "нужна проверенная копия")
    installed = (dest / MD).read_bytes()
    require(sha256(installed) == report["comparison"]["installed_md_sha256"], "MD копии изменился")
    data = candidate.read_bytes()
    require(sha256(data) == report["candidate_sha256"], "изменился проект")
    modules = reviewed(data)
    changes = instrument(modules)
    cf, metadata, actual, forms = md77._open(installed, None)
    require({m.file: m.raw.decode("cp1251").replace("\r\n", "\n") for m in actual} == modules,
            "модули после загрузки отличаются от сборки")
    old_forms = {f.file: f.text for f in md77._open(data, None)[3]}
    require(all(old_forms.get(f.file) == f.text for f in forms if f.module_file in changes),
            "формы после загрузки отличаются от сборки")
    folder = dest / "h77-test-modules"
    folder.mkdir()
    for file, source in changes.items():
        path = folder / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, "utf-8")
    path = dest / "h77-test.md"
    built = md77.build(dest / MD, folder, path, allow_schema=False)
    require(Metadata(path.read_bytes()).stream == metadata.stream and not built["changed_forms"]
            and {item["file"] for item in built["changed"]} == set(changes),
            "у тестовой версии должны меняться только три модуля")
    report["instrumentation"] = {"schema_unchanged": True, "dialogs_unchanged": True, "original_lines_retained": True,
                                 "modules": list(changes), "sha256": built["output"]["sha256"]}
    os.replace(path, dest / MD)


def card(ui, number):
    """Use the real item dialog's list and save button, then verify a fresh read in 1C."""
    windows = ui.form.inventory()
    combos = [w for w in windows if w["class"].lower() == "combobox" and w["visible"] and w["enabled"]]
    for combo in combos:
        if combo["id"] != 4153:
            continue
        state = ui.form.choice_state(combo["hwnd"])
        require(state["items"] == ["Не маркируется", *GROUPS], "не совпал список групп в карточке")
        require(state["index"] == (0 if number == 8 else number - 1), "не совпала группа после открытия карточки")
        controls = [w for w in windows if w["parent"] == combo["parent"]]
        inspection = {"controls": controls, "chain": [{"hwnd": combo["parent"]}]}
        if number == 7:
            button = next(w for w in controls if w["id"] == 4152 and w["text"] == "Х")
            require(ui.send(button["hwnd"], 0xF5) == 0, "ошибка очистки")
        else:
            change, pending = ui.form.select_item(inspection, combo["id"], GROUPS[(number - 1) % 7])
            require(pending is not None and pending.done(5), "не завершился выбор группы")
            ui.form.verify_selection(change, pending.outcome)
            require(change["selection_verified"], "группа не выбрана")
        require(ui.form.choice_state(combo["hwnd"])["index"] == number % 7, "неверная строка списка")
        save = [w for w in controls if w["class"].lower() == "button" and w["visible"] and w["enabled"]
                and w["text"].replace("&", "") in ("ОК", "OK")]
        require(len(save) == 1 and ui.form.post(save[0]["hwnd"], 0xF5)[0], "не найдена кнопка записи ОК")
        return True
    return False


def events(dest):
    try:
        return (dest / EVENTS).read_text("cp1251").splitlines()
    except (FileNotFoundError, PermissionError):
        return []


def receipt_button(ui, caption):
    buttons = [w for w in ui.form.inventory() if w["class"].lower() == "button"
               and w["visible"] and w["enabled"] and w["text"].replace("&", "") == caption]
    require(len(buttons) == 1 and ui.form.post(buttons[0]["hwnd"], 0xF5)[0],
            "недоступна кнопка чека " + caption)


def run(ui, dest, report):
    import scenario77
    answers = report["answers"] = []
    start = time.monotonic()
    cards, last = 0, []
    clicked = report["receipt_buttons"] = []
    while time.monotonic() - start < 120:
        time.sleep(0.12)
        seen = events(dest)
        if seen:
            last = seen
            report["enterprise_checked"] = seen[0] == "startup=1"
            report["stage"] = "scenarios"
            report["events"] = seen
            for line in seen:
                name, _, value = line.partition("=")
                if name in TESTS:
                    report["scenarios"][name] = {"status": "passed" if value == "1" else "failed"}
                require(value == "1", "проверка 1С: " + name)
        if ui.proc.poll() is not None or "done=1" in last:
            break
        if cards < 8 and f"open-{cards + 1}=1" in last:
            if card(ui, cards + 1):
                cards += 1
                report["cards"] = cards
                continue
        if "button-ready=1" in last and (not clicked or (len(clicked) == 1 and len(answers) == len(STEPS) - 1)):
            caption = "Закрыть" if clicked else "Сканировать марку"
            receipt_button(ui, caption)
            clicked.append(caption)
            continue
        for window in ui.windows():
            if window["text"].startswith("1Cv7 - ") or "номенклатуре" in window["text"].lower():
                continue
            text = scenario77.dialog_text(window)
            require(len(answers) < len(STEPS), "неожиданное окно 1С: " + text)
            title, options = STEPS[len(answers)]
            step = {"target": title, **options}
            button, field, issue = scenario77.answer_plan(step, window)
            require(not issue, issue)
            answer = (ui.form.escape_dialog(window, step, field) if "key" in step else
                      ui.form.answer(window, button, field, step.get("text")))
            require(answer.get("requested"), "диалог не принял ответ: " + str(answer.get("refused")))
            until = time.monotonic() + 5
            while ui.form.alive(window["hwnd"]) and time.monotonic() < until:
                time.sleep(0.04)
            require(ui.form.window_missing(window["hwnd"]), "диалог не закрыт")
            answers.append({"dialog": title, "message": answer["message"], "closed": True,
                            "response": options.get("key") or options.get("button")})
            break
    require("done=1" in last and len(answers) == len(STEPS) and cards == 8 and len(clicked) == 2
            and set(report["scenarios"]) == set(TESTS), "не подтверждены все сценарии 1С")
    until = time.monotonic() + 10
    while ui.proc.poll() is None and time.monotonic() < until:
        time.sleep(0.1)


def exercise(exe, dest, user, candidate, report):
    from .tis_windows77 import session
    prepare(dest, candidate, report)
    try:
        with session(exe, dest, user, "ENTERPRISE") as ui:
            run(ui, dest, report)
    finally:
        if (dest / LOG).is_file():
            errors = [line.split(";", 7)[-1][:400] for line in (dest / LOG).read_text("cp1251", errors="replace").splitlines()
                      if ";GrbgSyntaxErr;" in line or ";GrbgRuntimeErr;" in line]
            report["diagnostics"] = errors[:8]
            require(not errors, "диагностика 1С: " + errors[0] if errors else "")
