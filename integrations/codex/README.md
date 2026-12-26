# harness77 для Codex

В новом чате наберите `@harness77`, выберите плагин и добавьте задачу. Например, «@harness77 проверь модуль обработки в открытом проекте и покажи ошибки по строкам» или «@harness77 покажи план изменений MD из каталога modules без запуска 1С».

В локальном каталоге есть манифест, навык и конфигурация MCP по stdio. Python запускается в изолированном режиме. Конфигурации 1С, данные, пароли и пути к базам в плагин не включены.

## Установка на другую машину

Из корня репозитория в окружении Python 3.11 или новее с установленными зависимостями сборки выполните

```powershell
python -m pip install --no-build-isolation -e .
python -I -B -X utf8 -m harness77 md-plan --help
codex plugin marketplace add ./integrations/codex
codex plugin add harness77@local-harness77
codex plugin list --marketplace local-harness77 --json
```

В ответе ожидаются `installed: true` и `enabled: true`. Приложение должно видеть тот же `python` в PATH. При установке в режиме `-e` оставьте исходный каталог на месте. Этот вариант использует контроллеры текущего дерева. Для нативного запуска также нужен подготовленный стенд 1С 7.70.027 под Windows.

Если подсказка по `@` ещё не обновилась, перезапустите Codex и откройте новый чат. [Руководство по плагинам Codex](https://developers.openai.com/plugins/build/plugins).

## Что доступно

- `lint`, `compiler-protocol` и `triage` проверяют код и разбирают протоколы.
- `extract`, `form-extract` и `build` работают с ERT.
- `md-extract`, `md-plan` и `md-build` читают, проверяют и собирают конфигурацию.
- `tis-check` и `tis-upgrade` проверяют [ТиС 9.2 на отдельной копии](../../examples/tis-marking/README.md).
- `run`, `suite` и `visual-compare` запускают сценарии и сравнивают снимки.

Передавайте абсолютные пути. Каталог процесса MCP может отличаться от каталога проекта. [Аргументы инструментов](../../docs/contracts.md#MCP-сервер--команда-mcp-задача-014).
