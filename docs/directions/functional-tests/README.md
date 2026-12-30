# Функциональное тестирование

[Все направления](../README.md) · [Задача №167. Записать поведение до правки](../../tasks/167-behavior-baseline.md)

Проверяйте наблюдаемый результат работы программы. Например, после записи
документа откройте его заново и сверьте сохранённую сумму с ожидаемой.
Изменения внешнего вида проверяйте [по снимкам](../visual-tests/README.md).

## С чего начать

Сначала проверьте сам сценарий без запуска 1С. В [профиле](../../../examples/full-cycle/project.toml)
тест `control-42` ожидает строку `"42"` от команды `execute`.
После [установки пакета](../../development.md) запустите из корня
репозитория полный цикл на симуляторе.

```powershell
harness77 run --project examples/full-cycle/project.toml `
  --stand examples/full-cycle/stand-simulation.toml `
  --output-root .artifacts/runs
```

Ожидайте `status=passed`, код выхода `0` и `platform_checked=false`.
В файле `.artifacts/runs/<run_id>/run.json` найдите этап `tests` и
строку `control-42`. Поле `value_met=true` означает совпадение значения
из [сценария симулятора](../../../examples/full-cycle/scenario.json) с ожиданием.
Симулятор не исполняет [выражение 6 × 7](../../../examples/full-cycle/module.1s) в 1С.

Для проверки на 1С 7.7 подготовьте реальный шаблон ERT и локальный
[профиль стенда](../../../examples/full-cycle/stand-native.toml.example)
с выделенной тестовой базой. В примере `form.ert` синтетический.
У успешного нативного прогона проверьте `platform_checked=true`,
общий статус `passed` и результат нужного теста.

Для [записи эталона до правки](../../../examples/behavior-baseline/README.md)
выполните два прогона формы на свежих копиях. `behavior-baseline` сравнит
каждую строку и проводку с эталоном, даже когда итог документа не изменился.

## Где дорабатывать

- [Выполнение одного прогона](../../../src/harness77/run77.py) и [наборов сценариев](../../../src/harness77/suite77.py).
- [Тесты статусов и ожидаемых значений](../../../tests/test_run77.py).
- [Полный цикл](../../../examples/full-cycle/README.md) и [пример записи и повторного открытия документа](../../../examples/document-form-cycle/README.md).
