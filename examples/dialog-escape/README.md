# Отмена ввода марки в 1С 7.7

Подготовьте стенд forms по [инструкции](../stand-init/README.md) с контроллером из этой версии. Нужен шаблон FIO.ERT из квалифицированной тестовой базы. Генератор создаёт пять самостоятельных проектов в новом каталоге.

```powershell
python examples/dialog-escape/prepare.py --template $fio --output .local/escape
foreach ($case in 'escape-empty','escape-filled','button-empty','button-filled','wrong-title') {
    python -m harness77 run --project ".local/escape/$case.toml" --stand $stand --output-root .artifacts/escape
    $expected = if ($case -eq 'wrong-title') { 1 } else { 0 }
    if ($LASTEXITCODE -ne $expected) { throw $case }
}
python examples/dialog-escape/verify.py .artifacts/escape
```

Для этой серии используйте отдельный каталог отчётов. Проверка сверяет SHA-256 протоколов, шаги, способ ответа, сообщения формы и завершение всех пяти запусков.

Варианты шага после кнопки «Подбор» в разных запусках

```toml
{ dialog = "Сканируйте марку. Пропуск — Отмена или Esc", key = "Escape", text = "DISCARD-77" }
{ dialog = "Сканируйте марку. Пропуск — Отмена или Esc", button = "Отмена", text = "DISCARD-77" }
```

Для пустого ввода опустите `text`. Клавиша и кнопка взаимоисключающие. В режиме Escape контроллер проверяет процесс, поток, владельца, активный диалог и фокус в поле. После заполнения он повторяет проверку и адресует полю WM_KEYDOWN и WM_KEYUP. Глобальная клавиатура не используется.

В `platform-result.json` откройте шаги операции `result`. На шагах 2 и 8 проверяйте ответ, способ и закрытие окна. На шагах 3 и 9 проверяйте сообщения формы. В каждой серии после отмены ввод с OK доступен, счётчик проверки меняется только при OK. Отрицательный вариант `wrong-title` останавливается на шаге 2 с отказом до отправки клавиши. Закрытие при очистке учитывается отдельно.

[Результаты проверки](../../docs/tasks/116-118-acceptance.md)
