# Быстрое тестирование

[Все направления](../README.md) · [Задача №126. Проверить сравнение после «Возврат»](../../tasks/126-return-comparison.md)

После правки модуля проверьте вызовы, имена и переменные без запуска 1С.
Линтер разбирает часть языка 7.7. Компиляцию и результат расчёта проверяйте
отдельно на [функциональном тестировании](../functional-tests/README.md).

## С чего начать

После [установки пакета](../../development.md) из корня репозитория
проверьте [модуль обработки](../../../examples/full-cycle/module.1s)
вместе с [его формой](../../../examples/full-cycle/form.ert).

```powershell
harness77 lint examples/full-cycle/module.1s --dialog examples/full-cycle/form.ert --format json
```

Ожидайте `status=passed`, `errors=0` и пустой список `skipped_checks`.
В `checked_modules` видно, что для модуля применено правило L7711 о чтении
необъявленных переменных. При `failed` ищите в `diagnostics` правило и строку.

Повторите проверку без описания формы.

```powershell
harness77 lint examples/full-cycle/module.1s --format json
```

Теперь ожидайте `blocked` и код выхода `2`. Даже при нуле ошибок в
`skipped_checks` появится L7711. Чтобы проверить собственный текстовый
модуль, передайте через `--dialog` его ERT или JSON с описанием формы.

## Где дорабатывать

- [Правила и статусы](../../../src/harness77/lint77.py) и [анализ потока управления](../../../src/harness77/lint_flow77.py).
- [Тесты линтера](../../../tests/test_lint77.py) и [проверки контекста](../../../tests/test_lint77_context.py).
- [Параметры и ограничения анализа](../../contracts.md#статический-анализ-и-импорт-протокола).
