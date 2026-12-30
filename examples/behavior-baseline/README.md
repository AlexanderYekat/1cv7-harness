# Как сохранить результат и правило проекта

Сценарий [033](../document-form-cycle/README.md) записывает, проводит и заново
открывает `Документ.ГотоваяПродукция`. После открытия он читает комментарий,
две строки и итог. Отдельное чтение проверяет сохранённый документ и проводки.
На этом примере можно [сравнить поведение](../../docs/tasks/167-behavior-baseline.md)
или [передать решение в новую сессию](../../docs/tasks/132-project-rules.md).

## Подготовка

Работайте из корня исходного репозитория на Windows с Python 3.11+.
Нужен разрешённый учебный стенд 7.70.027 с профилем `forms`, установленными
компонентами, шаблоном `ExtForms/rp14q1.GRP/FIO.ERT` в исходной базе и отдельным
зарегистрированным `copy_path`. Выполняйте сценарии на этом пути по одному.
Для отчётов с пробелами или кириллицей нужен доступный короткий временный
каталог с ASCII-именем без пробелов. [Подробности №121](../../docs/tasks/121-forms-output-path.md).

Используйте [wheel из текущей рабочей версии](../../docs/development.md)
в отдельном окружении. Укажите локальный путь к своему профилю стенда.
Пример команд PowerShell для среды с установленными зависимостями сборки
из `requirements-build.txt` приведён ниже.

```powershell
$stand = (Resolve-Path '.local/stand-qualified/stand.toml').Path
python -m pip wheel . --no-build-isolation --no-index --no-deps --wheel-dir .artifacts/wheel
$wheel = (Resolve-Path '.artifacts/wheel/harness77-0.18.0-py3-none-any.whl').Path
python -m pip install --no-index --no-deps --force-reinstall $wheel

function New-DocumentCheckProject($dir, $case) {
    python examples/behavior-baseline/prepare.py --stand $stand --output $dir --case $case
    if ($LASTEXITCODE) { throw 'Не удалось подготовить проект' }
    python -m harness77 connect --directory $dir --project "$dir/project.toml" `
        --stand "$dir/stand.toml" --suite "$dir/suite.toml" --wheel $wheel
    if ($LASTEXITCODE) { throw 'Проверьте подключение' }
    python -m harness77 doctor --project "$dir/project.toml" --stand "$dir/stand.toml" `
        --output-root "$dir/.artifacts/runs"
    if ($LASTEXITCODE) { throw 'Проверьте готовность стенда' }
}
```

[Подготовка](prepare.py) создаёт новую папку, копирует шаблон и учебный модуль,
записывает профили с путями к компонентам. Храните её локально. `doctor`
проверяет предпосылки. Сами запуски выполняет `suite`. Для чтения прогонов по
номеру оставляйте `runs` внутри `.artifacts` подключённого проекта.
Для повторения всего примера выберите новые имена проектов и файла эталона.

## Два прогона до правки

```powershell
$dir = '.local/сверка 167'
$reference = '.artifacts/document-033.json'
New-DocumentCheckProject $dir before
python -m harness77 suite --suite "$dir/suite.toml" --stand "$dir/stand.toml" `
    --output-root "$dir/.artifacts" --suite-id before
$runs = (Get-Content "$dir/.artifacts/before/suite.json" -Raw -Encoding UTF8 | ConvertFrom-Json).scenarios
python -m harness77 behavior-baseline --directory $dir --baseline $reference `
    --record $runs[0].run_id $runs[1].run_id
```

Проверяющий хранит файл за пределами изменяемой папки и ограничивает доступ к нему.
Команда создаёт только новый файл. Контрольная сумма помогает заметить порчу,
она не удостоверяет автора. У двух прогонов должны совпадать входы и результаты,
кроме номера, времени старта, длительности и дескриптора окна. Для правки
может измениться версия проектных входов. Сохраняются идентификатор проекта,
стенд, версия платформы и harness77, сроки и режим ожидания копии.
Допустимых изменений прикладных полей в этом примере нет.

```powershell
python -m harness77 suite --suite "$dir/suite.toml" --stand "$dir/stand.toml" `
    --output-root "$dir/.artifacts" --suite-id confirm --scenario first
$confirm = (Get-Content "$dir/.artifacts/confirm/suite.json" -Raw -Encoding UTF8 | ConvertFrom-Json).scenarios
python -m harness77 behavior-baseline --directory $dir --baseline $reference --compare $confirm[0].run_id

$other = '.local/control167'
New-DocumentCheckProject $other same-total
python -m harness77 suite --suite "$other/suite.toml" --stand "$other/stand.toml" `
    --output-root "$other/.artifacts" --suite-id control
$control = (Get-Content "$other/.artifacts/control/suite.json" -Raw -Encoding UTF8 | ConvertFrom-Json).scenarios
python -m harness77 behavior-baseline --directory $other --baseline $reference --compare $control[0].run_id
```

При повторе без правки ожидайте `passed` и пустой `differences`. В контрольном
проекте сценарий сам ожидает `5 × 6` вместо `3 × 10`, поэтому проходит в 1С.
Внешнее сравнение возвращает `failed` с кодом `1`. При прежнем итоге 70 видны
новые количество, стоимость и первая проводка. Отсутствующий номер, неполные
данные или неподтверждённая очистка дают `blocked` с причиной и кодом `2`.

## Правило границы дня

[Решение](rule.json) относится только к учебному отчёту. [Код проверки](day-boundary.1s)
берёт из сохранённого документа суммы 30 и 40. Даты операций заданы в проверке
для первой и второй строки соответственно. Включаем 31 января 2025 года и
исключаем 1 февраля, проверяя обе части `30|40`.

```powershell
$day = '.local/day132'
New-DocumentCheckProject $day day-boundary
python -m harness77 suite --suite "$day/suite.toml" --stand "$day/stand.toml" `
    --output-root "$day/.artifacts" --suite-id original --scenario first
$first = (Get-Content "$day/.artifacts/original/suite.json" -Raw -Encoding UTF8 | ConvertFrom-Json).scenarios
python -m harness77 project-rules --directory $day --record examples/behavior-baseline/rule.json `
    --run-id $first[0].run_id
```

В новой сессии откройте тот же проект. Проверьте `scope`, `reason`, `example`,
`test`, `expected`, `applicable` и версию входов в `evidence`. Вновь выполните
проверку на отдельной копии.

```powershell
$day = '.local/day132'
python -m harness77 project-rules --directory $day
python -m harness77 handoff "$day/.artifacts/original/suite.json" --workspace $day `
    --stand "$day/stand.toml" --suite "$day/suite.toml"
python -m harness77 suite --suite "$day/suite.toml" --stand "$day/stand.toml" `
    --output-root "$day/.artifacts" --suite-id repeat --scenario repeat
```

Реестр `.harness77/rules.json` привязан к каталогу и профилю проекта.
Изменённое основание даёт `recheck` и код `1`. Для подтверждения новой версии
проверьте результат ещё раз и укажите `--record`, новый `--run-id` и `--replace`.
Файл из другой папки блокируется с кодом `2`. Правила без основания не действуют.
Тесты и команды из входного JSON автоматически не выполняются.
