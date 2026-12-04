# Как проверить внешнюю обработку 1С 7.7 с harness77 и прочитать run.json

Обработка собралась. Откуда узнать, вернула ли она нужное значение? Покажу на примере с результатом 42, как задать ожидание, запустить проверку и найти причину сбоя в отчёте. Для повторения нужны Windows, PowerShell 7, Git и Python 3.11 или новее. Первый прогон работает на симуляторе, поэтому базу 1С готовить не требуется.

## Что именно проверяем

В каталоге `examples/full-cycle` лежат шаблон обработки `form.ert`, исходник `module.1s` и профили проекта и стенда. В модуле есть функция `Harness77Контроль()`, которая возвращает `6 * 7`. Обработчик `ПриОткрытии()` по команде `execute` передаёт ответ вызывающей стороне. Профиль проекта описывает проверку в секции `[[platform.tests]]`.

```toml
name = "control-42"
command = "execute"
expect = "passed"
expect_value = "42"
```

Здесь проверяются два условия. Операция `execute` должна завершиться успешно и вернуть строку `"42"`. На нативном стенде ответ выдаёт 1С. В учебном профиле `stand-simulation.toml` ответ операции берётся из `scenario.json`. Анализ модуля, сборку ERT и сравнение с ожиданием harness77 выполняет в обоих случаях. Если отредактировать формулу в модуле, симулятор продолжит отдавать заданный в сценарии ответ.

## Первый прогон

Возьмём пример и пакет одной версии. Команды ниже выполняются в одном окне PowerShell.

```powershell
git clone --depth 1 --branch v0.18.0 https://github.com/AlexanderYekat/1cv7-harness.git
Set-Location 1cv7-harness
py -3 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --no-deps https://github.com/AlexanderYekat/1cv7-harness/releases/download/v0.18.0/harness77-0.18.0-py3-none-any.whl

$cli = '.\.venv\Scripts\harness77.exe'
$example = 'examples/full-cycle'
$stand = "$example/stand-simulation.toml"
$summary = & $cli run --project "$example/project.toml" --stand $stand | ConvertFrom-Json
$summary | Select-Object status, exit_code, platform_checked, run_dir
```

Получится `passed`, код `0`, `platform_checked = false`. Последнее поле указывает на симуляцию. В `run_dir` лежат результаты именно этого запуска. При следующем вызове команда создаст новый каталог.

```powershell
$report = Get-Content -Raw -Encoding utf8 (Join-Path $summary.run_dir 'run.json') | ConvertFrom-Json
$report.stages | Select-Object stage, status
($report.stages | Where-Object stage -eq tests).tests |
    Select-Object name, expect_value, value, expectation_met
```

В отчёте четыре этапа — `static`, `build`, `platform_check` и `tests`. В первом прогоне каждый получил `passed`. Строка `control-42` содержит ожидание `42`, полученное значение `42` и `expectation_met = true`.

## Как выглядит провал проверки

Оставим ответ симулятора равным 42, а в копии профиля потребуем 41. Сохраним копию рядом с оригиналом, чтобы относительные пути к шаблону и модулю указывали на те же файлы.

```powershell
$copy = "$example/wrong-expectation.toml"
$profile = Get-Content -Raw -Encoding utf8 "$example/project.toml"
$profile.Replace('expect_value = "42"', 'expect_value = "41"') |
    Set-Content -Encoding utf8NoBOM $copy

$failed = & $cli run --project $copy --stand $stand | ConvertFrom-Json
$failed | Select-Object status, exit_code, run_dir
$report = Get-Content -Raw -Encoding utf8 (Join-Path $failed.run_dir 'run.json') | ConvertFrom-Json
($report.stages | Where-Object stage -eq tests).tests |
    Select-Object name, status, expect_value, value, expectation_met
```

| Поле | Первый прогон | После изменения ожидания |
| --- | --- | --- |
| Итог и код выхода | `passed`, 0 | `failed`, 1 |
| Статус операции `execute` | `passed` | `passed` |
| Ожидалось / получено | 42 / 42 | 41 / 42 |
| `expectation_met` | `true` | `false` |

Эти строки объясняют, почему успешно собранная обработка дала красный тест. Этап `build` собрал ERT, операция вернула ответ, а расхождение обнаружилось на этапе `tests`. Другой случай — итог `blocked` с кодом 2. Тогда начните с `reason` и статуса этапа, на котором прервалась проверка.

Для проверки самой формулы в 1С понадобится нативный стенд. Рядом с учебным профилем лежит `stand-native.toml.example`. Для него потребуются установленная 1С 7.7, подготовленная тестовая база и реальный шаблон внешней обработки. После запуска проверьте в сохранённом отчёте `platform_checked`, а затем сравните ожидаемое и фактическое значения тем же способом. [Исходники примера и профили стендов](https://github.com/AlexanderYekat/1cv7-harness/tree/v0.18.0/examples/full-cycle).
