# WebView2 в форме 1С 7.7

Пример помещает 32-разрядный WebView2 в именованный элемент «Текст».
FormEx передаёт дескриптор элемента, а модуль формы отправляет номер документа
странице и читает её ответ через COM. При заполненной дате форма включает её
в сообщение. Для пустой даты ожидается `ack:Документ 42`.

Для сборки нужны Windows, Python, компилятор .NET Framework и SDK
Microsoft.Web.WebView2 версии 1.0.3537.50. Для запуска установите WebView2
Runtime. Сборщик сверяет SHA-256 пакета и выбирает библиотеку загрузчика x86.
[SDK на NuGet](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3537.50) ·
[Обмен сообщениями WebView2](https://learn.microsoft.com/en-us/microsoft-edge/webview2/how-to/communicate-btwn-web-native).

```powershell
$sdk = '.artifacts/webview2-sdk.nupkg'
$package = '.artifacts/webview2'
Invoke-WebRequest -Uri 'https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.3537.50/microsoft.web.webview2.1.0.3537.50.nupkg' -OutFile $sdk
python examples/webview2/build.py --sdk $sdk --output $package
python examples/webview2/with_viewer.py $package "$package/CheckHost.exe" "$package/check-profile"
```

Тест открывает локальную страницу в 32-разрядном Windows-клиенте и проверяет
полученный ответ. `with_viewer.py` регистрирует `Harness77.WebView` в профиле
текущего пользователя на время работы клиента. Регистрация снимается после его
выхода. При занятом идентификаторе запуск возвращает ошибку. Страница загружается
из подкаталога `page` через локальный виртуальный узел WebView2.

Для проверки в 1С нужны установленный harness77 и тестовый стенд с адаптером
форм и FormEx. Для нативного запуска укажите внешнюю форму-отчёт с одной кнопкой,
например `rp14q1.GRP/REKLAMA.ERT` из комплекта регламентированных отчётов.
Каталоги сборки и профиля проекта должны быть новыми.

```powershell
$project = '.artifacts/webview2-form'
$template = '.local/bases/base-for-test/ExtForms/rp14q1.GRP/REKLAMA.ERT'
python examples/webview2/prepare.py --template $template --output $project
python examples/webview2/with_viewer.py $package harness77 run --project "$project/project.toml" --stand .local/stand-qualified/stand.toml --output-root .artifacts/webview2-runs
```

Сценарий нажимает «Открыть», дожидается сообщения `ready`, отправляет строку
и ждёт ответа страницы. Кнопка «Прочитать» выводит полученную строку через
`Сообщить` в 1С. Эта последняя проверка отличает ответ, действительно
прочитанный модулем формы, от изменения подписи окна.

4 декабря 2026 года самостоятельный x86-клиент прошёл проверку с WebView2
Runtime 158.0.4370.45. Страница ответила на строку `Документ 42` значением
`ack:Документ 42`. После выхода клиента временная регистрация была снята.

Тот же обмен проверен в настоящей 1С 7.70.027 на форме, собранной из
`REKLAMA.ERT`. Все шесть шагов прошли. В свидетельстве окна записаны
тексты `ready` и `ack:Документ 42`, а после нажатия «Прочитать» этот же
ответ появился в сообщениях платформы. Сеанс закрылся штатно.
