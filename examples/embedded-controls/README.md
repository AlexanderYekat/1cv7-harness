# ActiveX и HTML-панель в форме 1С 7.7

Пример размещает `Shell.Explorer.2` в именованном элементе «Текст». На одной странице находятся календарь загрузки склада, график продаж за два месяца и редактируемое описание товара. После выбора месяца модуль 1С показывает документы этого месяца. Кнопка формы «Прочитать описание» считывает HTML из редактора. В примере используются демонстрационные документы и данные календаря.

## Привязка элемента

В описании формы версии 3 задайте свойство `activex` у `STATIC` без формулы. Имена элемента и фабрики должны быть допустимыми и уникальными в форме и модуле.

```json
{
  "class": "STATIC",
  "caption": "HTML",
  "identifier": "Панель77",
  "x": 12,
  "y": 20,
  "width": 410,
  "height": 246,
  "activex": {"progid": "Shell.Explorer.2", "factory": "СоздатьПанель77"}
}
```

Сборка сохраняет запись `STATIC` в диалоге и добавляет в модуль функцию `СоздатьПанель77()`. Функция создаёт контейнер 1С++ `АктивИкс`, привязывает его через `УстановитьАтрибут`, вызывает `СоздатьЭУ` для зарегистрированного x86-контрола и возвращает контейнер. При ручном открытии форму инициализирует событие FormEx `ПослеОткрытия`. Кнопка «Открыть панель» вызывает ту же процедуру. Модуль получает браузер через `Контейнер.Объект` и освобождает контейнер при закрытии формы. События доставляются процедурам вида `<identifier>_<event>`. [Справка 1С++ по классу «АктивИкс»](https://www.1cpp.ru/docum/icpp/html/ActiveX.html).

Браузер открывает `about:blank`. Обработчик `Панель77_DocumentComplete` вставляет локальный HTML в DOM. Щелчок по месяцу задаёт известный маркер в заголовке документа, а `Панель77_TitleChange` принимает допустимый месяц, выбирает демонстрационные накладные и обновляет блок документов. Форматирование работает с выделенным текстом `contenteditable`; при чтении описания модуль получает `innerHTML`. Механизм предназначен для установленного браузерного компонента Internet Explorer. [Событие DocumentComplete](https://learn.microsoft.com/en-us/previous-versions/windows/internet-explorer/ie-developer/platform-apis/aa768282%28v%3Dvs.85%29) · [Интерфейс DWebBrowserEvents2](https://learn.microsoft.com/en-us/previous-versions/windows/internet-explorer/ie-developer/platform-apis/aa768283%28v%3Dvs.85%29).

## Сборка и проверка

Требуются Windows с зарегистрированным 32-разрядным `Shell.Explorer.2` и стенд 1С 7.7 с 1С++, адаптером форм и зарегистрированной копией базы. Для нативного запуска укажите внешнюю форму-отчёт с одной кнопкой, например `rp14q1.GRP/REKLAMA.ERT` из комплекта регламентированных отчётов. Команда подготовки создаёт отдельный проект с `form.json`, модулем и встроенным HTML.

```powershell
$template = '.local/bases/base-for-test/ExtForms/rp14q1.GRP/REKLAMA.ERT'
python -X utf8 -B examples/embedded-controls/prepare.py --template $template --output .artifacts/embedded-controls
harness77 build --template .artifacts/embedded-controls/template.ert --source .artifacts/embedded-controls/module.1s --form .artifacts/embedded-controls/form.json --output .artifacts/embedded-controls/panel.ert
harness77 run --project .artifacts/embedded-controls/project.toml --stand .local/forms-stand.toml --output-root .artifacts/embedded-runs
```

Проверка ожидает открытие формы и ответ DOM с календарным значением, результатом выбора марта и изменённой HTML-разметкой после кнопки форматирования. В `run.json` сохранены сборка, вердикты платформы и тестов, а в каталоге `form/` — свидетельства окна.

4 декабря 2026 года сборка и обратное чтение ERT прошли. В отдельном 32-разрядном Windows WebBrowser из DOM прочитано `8 машин`, щелчок по марту дал заголовок `sales:2026-03`, а кнопка «Полужирный» заменила текст выделения на `<STRONG>Steel</STRONG>`. Это проверка самой HTML-страницы на MSHTML.

На шаблоне `REKLAMA.ERT` в 1С 7.70.027 подтверждены открытие формы, создание
`Shell.Explorer.2` и событие `DocumentComplete`. После фактического чтения
DOM форма показала «Календарь: 8 машин». Проверочный сценарий вызвал
щелчки по марту и кнопке форматирования внутри локальной страницы MSHTML.
Модуль формы прочитал выделенное полужирным слово «Сталь» из `innerHTML`
и подтвердил наличие накладной РН-037 после выбора марта. Все пять шагов
прошли на установленном wheel. [Интерфейс окна MSHTML](https://learn.microsoft.com/en-us/previous-versions/windows/internet-explorer/ie-developer/platform-apis/aa741364%28v%3Dvs.85%29).
