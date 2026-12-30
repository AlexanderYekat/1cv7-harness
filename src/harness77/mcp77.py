"""MCP server on stdio: the CLI operations as tools (task 014).

Except for in-process read operations, each tool is one CLI command.
A CLI call runs ``python -m harness77 <command> ...`` in a
child process with the tool's arguments mapped to the command's keys, so it returns
exactly what the CLI prints: the exit code, stdout and stderr (parsed when the
operation wrote JSON). The server holds no rules of its own. Only JSON-RPC goes to
stdout, one message per line; the server's own log goes to stderr.
"""

import argparse
from functools import cached_property
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID

from . import __version__, context77, find_example77, method_help77, project_links77, project_status77, run_status77
from .progress77 import MCP_PROGRESS_ENV, SUITE_PROGRESS_SUFFIX, read_suite_progress
from .report77 import SCHEMA_VERSION, sha256_bytes

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROGRESS_INTERVAL_S = 10.0
RUN_PROGRESS = {
    "copy-waiting": "ждёт освобождения пути копии",
    "copy-acquired": "готовит копию",
    "waiting": "ждёт освобождения стенда",
    "starting": "запускает 1С",
}
POLL_S = 0.2
CHILD = (sys.executable, *(("-I", "-B") if sys.flags.isolated else ()), "-m", "harness77")

INSTRUCTIONS = """\
harness77 — проверка разработки для 1С 7.7: статический анализ модулей, разбор протокола \
компилятора, извлечение и сборка ERT с формой, полный цикл проверки настоящей 1С (run), \
сравнение снимков формы. Начните с `project-status` без аргументов. Он показывает версии, \
настроенные режимы и причины блокировки разрешённого проекта без запуска и проверки 1С. \
Для продолжения по номеру вызовите `run-status` с единственным аргументом `run_id`. \
Проверьте актуальность входов, факт запуска 1С, итог тестов и очистку. Повторного запуска нет. \
Для поиска по подписи на форме документа вызовите `context` с query на проекте с привязанным MD. \
Для чтения процедуры повторите query с owner, routine и version из ответа. \
Для справки 7.7 вызовите `method-help` с name и при необходимости owner. \
Для поиска связей вызовите `project-links` с owner и md_version из context.version. \
Для примера из проверенного отчёта вызовите `find-example` с query и version из project-links. \
Остальные инструменты — команды CLI `harness77 <команда>` с теми же \
ключами. Ответ содержит код выхода и JSON операции. Код 0 означает успех, код 1 — дефект \
кода или провал теста, код 2 — ошибка входа, инфраструктуры или неполная проверка (isError). Для `run` и `suite` \
коды 0 и 1 требуют корректной итоговой сводки. Относительные \
пути отсчитываются от рабочего каталога сервера. Выход (output) — только новый файл или каталог: \
существующие не перезаписываются. run запускает 1С на базе стенда и может идти десятки минут; \
отмена запроса отменяет запуск. Утверждение визуальных эталонов и построение каталога \
платформы — только через CLI."""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "tool": {"type": "string"},
        "argv": {"type": "array", "items": {"type": "string"}, "description": "Аргументы harness77"},
        "cwd": {"type": "string"},
        "exit_code": {"type": "integer", "description": "Фактический код завершения CLI"},
        "stdout": {"description": "JSON операции, текст или null"},
        "stderr": {"description": "JSON отказа, текст или null"},
        "duration_s": {"type": "number"},
    },
    "required": ["tool", "argv", "cwd", "exit_code", "stdout", "stderr", "duration_s"],
}

TYPES = {"string": "строка", "boolean": "логическое", "integer": "целое", "number": "число",
         "array": "массив строк"}


class ArgumentError(ValueError):
    pass


class Arg:
    """One tool argument: ``flag`` None is positional (after ``--``); ``default`` is
    always passed, so every command has a key before ``--`` (the top-level parser
    takes a ``--`` that follows the command word itself)."""

    def __init__(self, name, flag, kind, description, *, required=False, choices=None, default=None):
        self.name, self.flag, self.kind, self.description = name, flag, kind, description
        self.required, self.choices, self.default = required, choices, default

    def schema(self):
        schema = {"type": "array", "items": {"type": "string"}} if self.kind == "array" else {"type": self.kind}
        if self.kind == "array" and self.required:
            schema["minItems"] = 1
        if self.choices:
            schema["enum"] = list(self.choices)
        if self.default is not None:
            schema["default"] = self.default
        schema["description"] = self.description
        return schema

    def check(self, value):
        if self.kind == "string":
            ok = isinstance(value, str)
        elif self.kind == "boolean":
            ok = isinstance(value, bool)
        elif self.kind == "integer":
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif self.kind == "number":
            ok = isinstance(value, (int, float)) and not isinstance(value, bool)
        else:
            ok = isinstance(value, list) and all(isinstance(item, str) for item in value)
        if not ok:
            raise ArgumentError(f"{self.name}: ожидается {TYPES[self.kind]}")
        if self.choices and value not in self.choices:
            raise ArgumentError(f"{self.name}: допустимо {', '.join(self.choices)}")
        if self.kind == "array" and self.required and not value:
            raise ArgumentError(f"{self.name}: нужен хотя бы один элемент")
        if any("\x00" in item for item in (value if isinstance(value, list) else [value]) if isinstance(item, str)):
            raise ArgumentError(f"{self.name}: символ NUL не передаётся в командную строку")


class Tool:
    def __init__(self, name, title, command, description, args, *, read_only, destructive=False,
                 cancel_file=False, output_schema=OUTPUT_SCHEMA):
        self.name, self.title, self.command, self.description, self.args = name, title, command, description, args
        self.read_only, self.destructive, self.cancel_file = read_only, destructive, cancel_file
        self.output_schema = output_schema

    def describe(self):
        return {"name": self.name, "title": self.title, "description": self.description,
                "inputSchema": {"type": "object", "properties": {a.name: a.schema() for a in self.args},
                                "required": [a.name for a in self.args if a.required],
                                "additionalProperties": False},
                "outputSchema": self.output_schema,
                "annotations": {"title": self.title, "readOnlyHint": self.read_only,
                                "destructiveHint": self.destructive, "idempotentHint": self.read_only,
                                "openWorldHint": False}}

    def argv(self, arguments):
        """The CLI arguments after ``harness77``; ArgumentError before any process starts."""
        if not isinstance(arguments, dict):
            raise ArgumentError("arguments: ожидается объект")
        unknown = sorted(set(arguments) - {arg.name for arg in self.args})
        if unknown:
            raise ArgumentError("неизвестные аргументы: " + ", ".join(unknown))
        options, positional = [], []
        for arg in self.args:
            if arg.name not in arguments:
                if arg.required:
                    raise ArgumentError(f"нет обязательного аргумента {arg.name}")
                if arg.default is not None:
                    options.append(f"{arg.flag}={arg.default}")
                continue
            value = arguments[arg.name]
            arg.check(value)
            if arg.flag is None:
                positional.extend(value if isinstance(value, list) else [value])
            elif arg.kind == "boolean":
                if value:
                    options.append(arg.flag)
            elif arg.kind == "array":
                options.extend(f"{arg.flag}={item}" for item in value)
            else:
                options.append(f"{arg.flag}={value}")
        return [*self.command, *options, *(["--", *positional] if positional else [])]


def _encoding(*choices):
    return Arg("encoding", "--encoding", "string", "Кодировка входа", choices=choices, default="auto")


def _tis_args(upgrade):
    return [Arg("base", "--base", "string", "Закрытый разрешённый источник ТиС 9.2", required=True),
            Arg("exe", "--exe", "string", "1cv7l.exe 7.70.027 x86", required=True),
            Arg("md_sha256", "--md-sha256", "string", "Подтверждённый SHA-256 MD", required=upgrade),
            Arg("dd_sha256", "--dd-sha256", "string", "Подтверждённый SHA-256 DD", required=upgrade),
            Arg("copy_path", "--copy-path", "string", "Свободный зарегистрированный путь копии", required=upgrade)]


TOOLS = (
    Tool("project-status", "Возможности текущего проекта", None,
         "Версии и доступность режимов по настройкам явно разрешённого проекта. "
         "Только чтение, без подготовки окружения, запуска и проверки 1С.",
         [], read_only=True, output_schema=project_status77.OUTPUT_SCHEMA),
    Tool("lint", "Статический анализ 1С 7.7", ("lint", "--format=json"),
         "Статический анализ модулей 1С 7.7 (lint77): текст TXT/1S/BSL, модуль ERT или модули 1Cv7.MD; "
         "JSON с диагностиками L77xx, контекстом каждого модуля в checked_modules и пропусками в skipped_checks. "
         "Код 1 — найдены ошибки кода. Если L7711 пропущена и ошибок кода нет, возвращается код 2.",
         [Arg("paths", None, "array", "Файлы TXT/1S/BSL/ERT/1Cv7.MD или каталоги исходников", required=True),
          Arg("include", "--include", "array", "Дополнительные маски имён файлов при обходе каталогов, например *.txt"),
          Arg("globals", "--globals", "array", "Текст глобального модуля или 1Cv7.MD с экспортными процедурами, функциями и переменными"),
          Arg("allow", "--allow", "array", "Имена функций внешнего контекста, разрешённые явно"),
          Arg("dialog", "--dialog", "string", "ERT или описание формы JSON — контекст формы текстовых модулей"),
          Arg("metadata", "--metadata", "string",
              "1Cv7.MD базы, на которой исполняются модули: имена объектов и реквизитов метаданных (L7712–L7714)"),
          Arg("strict", "--strict", "boolean", "Неизвестные вызовы, L7709, L7711–L7714 считать ошибками")],
         read_only=True),
    Tool("compiler-protocol", "Протокол Конфигуратора в JSON", ("compiler-protocol",),
         "Импорт сохранённого протокола ошибок Конфигуратора 1С 7.7 в JSON: путь, строка, колонка, "
         "сообщение. 1С не запускается. Код 1 — в протоколе есть ошибки, 2 — протокол непригоден.",
         [Arg("input", None, "string", "Файл протокола", required=True), _encoding("auto", "utf-8", "cp1251")],
         read_only=True),
    Tool("triage", "Корень и каскад протокола", ("triage",),
         "Разметка протокола компилятора 1С 7.7: у каждой диагностики корень, каскад, связывание или "
         "неизвестное — с причиной и уверенностью, и где компиляция остановилась.",
         [Arg("protocol", None, "string", "Протокол Конфигуратора или нативный протокол загрузки", required=True),
          Arg("source", "--source", "string", "Текст модуля: уточняет правила (вместе с ert нельзя)"),
          Arg("ert", "--ert", "string", "ERT, из которой взят модуль (вместе с source нельзя)"),
          _encoding("auto", "utf-8", "cp1251")],
         read_only=True),
    Tool("extract", "Модуль ERT в текст", ("extract",),
         "Извлечь текст модуля ERT в новый файл UTF-8.",
         [Arg("input", None, "string", "ERT", required=True),
          Arg("output", "--output", "string", "Новый файл в существующем каталоге", required=True)],
         read_only=False),
    Tool("form-extract", "Описание формы ERT", ("form-extract",),
         "Описание формы ERT в JSON (harness77-form, схема 3): элементы, подписи, координаты, формулы, "
         "типы полей, в том числе ссылочные по имени. Записывается в новый файл; правленное описание "
         "собирает build.",
         [Arg("input", None, "string", "ERT", required=True),
          Arg("output", "--output", "string", "Новый файл в существующем каталоге", required=True),
          Arg("metadata", "--metadata", "string", "1Cv7.MD базы: сверить виды ссылочных полей по именам")],
         read_only=False),
    Tool("build", "Сборка ERT", ("build",),
         "Собрать новую ERT: шаблон + текст модуля, с описанием формы — и форму. Результат проверяется "
         "обратным чтением, остальные потоки шаблона сохраняются, существующий файл не перезаписывается. "
         "Платформой не проверяет — для этого run.",
         [Arg("template", "--template", "string", "ERT-шаблон", required=True),
          Arg("source", "--source", "string", "Текст модуля", required=True),
          Arg("output", "--output", "string", "Новая ERT в существующем каталоге", required=True),
          _encoding("auto", "utf-8", "cp1251", "utf-16"),
          Arg("legacy_normalize", "--legacy-normalize", "boolean",
              "Разрешить прежние замены символов вне CP1251 с перечислением в отчёте"),
          Arg("form", "--form", "string", "Описание формы (JSON harness77-form): собрать и диалог"),
          Arg("metadata", "--metadata", "string", "1Cv7.MD целевой базы: сверка видов полей формы по именам")],
         read_only=False),
    Tool("md-extract", "Модули и формы 1Cv7.MD в файлы", ("md-extract",),
         "Извлечь все модули конфигурации 1Cv7.MD в новый каталог UTF-8 по именам объектов "
         "(ГлобальныйМодуль.1s, Документ/<Имя>/МодульДокумента.1s, …/Форма.1s…), рядом с модулем формы — "
         "описание её диалога (…/Форма.json, схема harness77-form), с индексом modules.json.",
         [Arg("input", None, "string", "1Cv7.MD", required=True),
          Arg("output", "--output", "string", "Новый каталог в существующем", required=True)],
         read_only=False),
    Tool("md-plan", "План изменений 1Cv7.MD", ("md-plan",),
         "Проверить изменения модулей, форм и schema77.json в памяти. Показать SHA-256 будущего файла, "
         "типы, номера и необходимость реорганизации без записи и запуска 1С.",
         [Arg("template", "--template", "string", "Исходный 1Cv7.MD", required=True),
          Arg("modules", "--modules", "string", "Рабочий каталог md-extract", required=True)], read_only=True),
    Tool("md-build", "Сборка 1Cv7.MD", ("md-build",),
         "Собрать новый MD из шаблона, модулей и форм. Метаданные меняются только с schema77.json. "
         "Изменение схемы требует загрузки Конфигуратором на изолированной копии через tis-upgrade. "
         "Обратное чтение файла не подтверждает работу 1С.",
         [Arg("template", "--template", "string", "1Cv7.MD-шаблон (база стенда)", required=True),
          Arg("modules", "--modules", "string", "Каталог модулей; отсутствующие файлы — без изменений",
              required=True),
          Arg("output", "--output", "string", "Новый 1Cv7.MD в существующем каталоге", required=True)],
         read_only=False),
    Tool("tis-check", "Проверка источника ТиС 9.2", ("tis-check",),
         "Проверить файлы DBF, DD, MD, платформу и регистрацию пути без запуска. "
         "Без подтверждённых SHA-256 возвращает хеши и отказ. Не подтверждать неизвестные файлы автоматически.",
         _tis_args(False), read_only=True),
    Tool("tis-upgrade", "Загрузка MD на одноразовой копии ТиС", ("tis-upgrade",),
         "Сверить сборку с проектом, запустить Конфигуратор на копии, сравнить данные и удалить копию. "
         "По умолчанию отклонить реорганизацию. Запускать только на разрешённых тестовых данных.",
         [*_tis_args(True),
          Arg("modules", "--modules", "string", "Проект со schema77.json", required=True),
          Arg("candidate", "--candidate", "string", "Выходной MD команды md-build", required=True),
          Arg("user", "--user", "string", "Пользователь 1С с пустым паролем", required=True),
          Arg("accept_reorganization", "--accept-reorganization", "boolean", "Подтвердить проверенный план в копии"),
          Arg("exercise", "--exercise", "boolean", "Проверить прикладные сценарии с отключённым оборудованием")],
         read_only=False),
    Tool("run", "Полный цикл на 1С 7.7", ("run",),
         "Полный цикл: статика → сборка → проверка настоящей 1С на базе стенда → тесты → отчёт "
         "(run.json в каталоге запуска). Профили проекта и стенда — TOML. С [configuration] в профиле "
         "проекта — и изменённые модули 1Cv7.MD на копии базы, база стенда не меняется. Может идти "
         "десятки минут; отмена запроса отменяет запуск и останавливает свою 1С.",
         [Arg("project", "--project", "string", "Профиль проекта TOML", required=True),
          Arg("stand", "--stand", "string", "Профиль стенда TOML", required=True),
          Arg("output_root", "--output-root", "string", "Корень каталогов запусков (по умолчанию .artifacts/runs)"),
          Arg("run_id", "--run-id", "string", "run_id (по умолчанию новый UUID)"),
          *[Arg(f"{phase}_timeout_s", f"--{phase}-timeout-s", "number", f"Срок фазы {phase}, секунды")
            for phase in ("open", "calculation", "cancel", "shutdown", "total")],
          Arg("reindex_timeout_s", "--reindex-timeout-s", "number",
              "Запас к сроку открытия, если прошлый сеанс 1С на базе был прерван")],
         read_only=False, destructive=True, cancel_file=True),
    Tool("suite", "Набор сценариев 1С 7.7", ("suite",),
         "Последовательный запуск профилей проектов из TOML-манифеста на одном стенде. "
         "Отдельный run.json для каждого сценария; общие suite.json и junit.xml. "
         "Сценарий с копией ждёт освобождения copy_path в пределах своего срока открытия. "
         "Провал теста не останавливает набор, отмена запроса останавливает текущий run и набор.",
         [Arg("suite", "--suite", "string", "TOML-манифест сценариев", required=True),
          Arg("stand", "--stand", "string", "Профиль стенда TOML", required=True),
          Arg("output_root", "--output-root", "string", "Корень результатов (по умолчанию .artifacts/suites)"),
          Arg("suite_id", "--suite-id", "string", "Имя нового каталога набора (по умолчанию UUID)"),
          *[Arg(f"{phase}_timeout_s", f"--{phase}-timeout-s", "number", f"Срок фазы {phase} каждого run, секунды")
            for phase in ("open", "calculation", "cancel", "shutdown", "total", "reindex")]],
         read_only=False, destructive=True, cancel_file=True),
    Tool("visual-compare", "Сравнение снимков формы", ("visual", "compare"),
         "Сравнить два PNG по пикселям вне масок; в новый каталог output пишутся diff.png и result.json. "
         "Код 1 — различия сверх допуска.",
         [Arg("baseline", None, "string", "Эталон PNG", required=True),
          Arg("actual", None, "string", "Снимок PNG", required=True),
          Arg("output", "--output", "string", "Новый каталог результата", required=True),
          Arg("masks", "--mask", "array", "Маски x,y,width,height"),
          Arg("channel_tolerance", "--channel-tolerance", "integer", "Допуск канала 0–255"),
          Arg("max_diff_pixels", "--max-diff-pixels", "integer", "Допустимое число отличающихся пикселей")],
         read_only=False),
)
# Keep the original tool sequence for callers iterating the CLI adapters.
RUN_STATUS = Tool("run-status", "Состояние проверки по номеру", None,
                  "Прочитать этап, версию входов и подтверждённые результаты run разрешённого проекта.",
                  [Arg("run_id", None, "string", "Номер запуска без пути", required=True)],
                  read_only=True, output_schema=run_status77.OUTPUT_SCHEMA)
CONTEXT = Tool("context", "От подписи формы документа к коду и данным", None,
               "Колонки, формулы, локальные вызовы и обращения к полям в MD из bindings.lint. "
               "Только статические факты. Для продолжения нужны тот же запрос и версия MD.",
               [Arg("query", "--query", "string", "Точная подпись или имя", required=True),
                Arg("owner", "--owner", "string", "Документ.Имя"),
                Arg("version", "--version", "string", "Версия снимка из первого ответа"),
                Arg("routine", "--routine", "string", "Имя процедуры или функции в форме указанного владельца"),
                Arg("offset", "--offset", "integer", "Значение next_offset из предыдущего ответа"),
                Arg("limit", "--limit", "integer", "Байты JSON фактов от 1024 до 65536", default=context77.LIMIT)],
               read_only=True, output_schema=context77.OUTPUT_SCHEMA)
METHOD_HELP = Tool("method-help", "Справка по методу 1С 7.7", None,
                   "Имя на русском или английском, владелец, число параметров и версия источника. "
                   "Установка и загрузка компонент не проверяются.",
                   [Arg("name", None, "string", "Точное имя метода или глобальной функции", required=True),
                    Arg("owner", "--owner", "string", "Владелец из matches, например Справочник")],
                   read_only=True, output_schema=method_help77.OUTPUT_SCHEMA)
INDEX_ARGS = [
    Arg("md_version", "--md-version", "string", "Версия MD из context.version"),
    Arg("version", "--version", "string", "Версия всех исходников из ответа поиска"),
    Arg("offset", "--offset", "integer", "Значение next_offset, требуется version"),
    Arg("limit", "--limit", "integer", "Байты JSON от 1024 до 65536", default=context77.LIMIT),
]
PROJECT_LINKS = Tool("project-links", "Связи объекта конфигурации", None,
                     "Чтение и присваивания, вызовы и неразрешённые имена в MD и разрешённых ERT и черновиках.",
                     [Arg("owner", None, "string", "Класс.Имя, например Документ.ЧекККМ", required=True),
                      *INDEX_ARGS], read_only=True, output_schema=project_links77.OUTPUT_SCHEMA)
FIND_EXAMPLE = Tool("find-example", "Пример из соседнего отчёта", None,
                    "Фрагменты и прямые зависимости из разрешённых отчётов с ранее проверенными MD и ERT. "
                    "Прогон подтверждает отчёт в целом. Исполнение каждой строки неизвестно.",
                    [Arg("query", None, "string", "Имена методов, процедур или реквизитов", required=True),
                     Arg("owner", "--owner", "string", "Ограничить пример объектом Класс.Имя"),
                     *INDEX_ARGS], read_only=True, output_schema=find_example77.OUTPUT_SCHEMA)
READERS = {
    CONTEXT: (context77.read_context, context77.result, "context_unavailable"),
    METHOD_HELP: (method_help77.read_help, method_help77.result, "catalog_unavailable"),
    PROJECT_LINKS: (project_links77.read_links, project_links77.result, "index_unavailable"),
    FIND_EXAMPLE: (find_example77.read_examples, find_example77.result, "index_unavailable"),
}
PUBLISHED_TOOLS = (TOOLS[0], RUN_STATUS, *READERS, *TOOLS[1:])
TOOLS_BY_NAME = {tool.name: tool for tool in PUBLISHED_TOOLS}


def _parse(data):
    text = data.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _valid_run_summary(summary, exit_code, requested_id):
    """Codes 0 and 1 are check results only with a matching run summary."""
    if not isinstance(summary, dict):
        return False
    run_id = summary.get("run_id")
    run_dir = summary.get("run_dir")
    stages = summary.get("stages")
    return (summary.get("status") == ("passed" if exit_code == 0 else "failed")
            and type(summary.get("exit_code")) is int and summary["exit_code"] == exit_code
            and isinstance(run_id, str) and bool(run_id) and (not requested_id or run_id == requested_id)
            and isinstance(run_dir, str) and bool(run_dir)
            and isinstance(stages, dict) and {"static", "build", "platform_check", "tests"} <= stages.keys()
            and all(status in ("passed", "failed", "blocked", "skipped") for status in stages.values())
            and all(isinstance(summary.get(key), bool) for key in ("platform_checked", "cancelled"))
            and all(key in summary and (summary[key] is None or isinstance(summary[key], str))
                    for key in ("reason", "timeout_phase")))


def _complete_file_evidence(evidence, name):
    return (isinstance(evidence, dict) and evidence.get("name") == name
            and evidence.get("complete") is True and evidence.get("exists") is True
            and type(evidence.get("size_bytes")) is int and evidence["size_bytes"] > 0
            and isinstance(evidence.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", evidence["sha256"]) is not None)


def _valid_suite_summary(summary, exit_code, requested_id):
    """A suite result requires a completed aggregate and its JUnit evidence."""
    if not isinstance(summary, dict):
        return False
    counts = summary.get("counts")
    if (not isinstance(counts, dict) or counts.keys() != {"passed", "failed", "blocked", "skipped"}
            or any(type(count) is not int or count < 0 for count in counts.values())):
        return False
    suite_id = summary.get("suite_id")
    junit = summary.get("junit")
    return (summary.get("status") == ("passed" if exit_code == 0 else "failed")
            and type(summary.get("exit_code")) is int and summary["exit_code"] == exit_code
            and isinstance(suite_id, str) and bool(suite_id) and (requested_id is None or suite_id == requested_id)
            and all(isinstance(summary.get(key), str) and summary[key] for key in ("suite_dir", "runs_dir"))
            and summary.get("complete") is True and summary.get("cancelled") is False
            and counts["blocked"] == counts["skipped"] == 0
            and counts["passed"] + counts["failed"] > 0 and bool(counts["failed"]) == (exit_code == 1)
            and "reason" in summary and (summary["reason"] is None or isinstance(summary["reason"], str))
            and _complete_file_evidence(junit, "junit.xml") and junit.get("path") == "junit.xml")


SUMMARY_CHECKS = {
    "run": ("run_id", _valid_run_summary),
    "suite": ("suite_id", _valid_suite_summary),
}


def _artifact_path_issue(path):
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            return f"{path.name} не является обычным файлом в ожидаемом каталоге"
    except FileNotFoundError:
        return f"{path.name} отсутствует"
    except (OSError, ValueError, RuntimeError):
        return f"не удалось проверить путь {path.name}"
    return None


def _suite_run_issue(row, runs_dir):
    run_id, evidence = row.get("run_id"), row.get("report")
    try:
        valid_id = isinstance(run_id, str) and str(UUID(run_id)) == run_id
    except ValueError:
        valid_id = False
    if not valid_id:
        return "некорректный run_id"
    if (not _complete_file_evidence(evidence, "run.json")
            or evidence.get("path") != f"../runs/{run_id}/run.json"):
        return "некорректная ссылка на run.json"

    path = runs_dir / run_id / "run.json"
    if issue := _artifact_path_issue(path):
        return issue
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return "run.json отсутствует"
    except OSError:
        return "не удалось прочитать run.json"
    if sha256_bytes(data) != evidence["sha256"]:
        return "SHA-256 run.json не совпадает с suite.json"
    if len(data) != evidence["size_bytes"]:
        return "размер run.json не совпадает с suite.json"
    try:
        report = json.loads(data)
    except ValueError:
        return "run.json содержит некорректный JSON"
    if not isinstance(report, dict) or report.get("operation") != "run" or report.get("run_id") != run_id:
        return "run_id или операция в run.json не совпадает с ожидаемыми"
    if (report.get("status") != row["status"] or type(report.get("exit_code")) is not int
            or report["exit_code"] != (0 if row["status"] == "passed" else 1)):
        return "статус или код run.json не совпадает с результатом сценария"
    return None


def _suite_runs_issue(suite, runs_dir):
    rows = suite.get("scenarios")
    if not isinstance(rows, list):
        return "suite.json не содержит список сценариев"
    counts = {"passed": 0, "failed": 0}
    seen = set()
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            return f"сценарий {index}: отсутствует идентификатор"
        label = f"сценарий «{row['id']}»"
        status = row.get("status")
        if status not in ("passed", "failed"):
            return f"{label}: некорректный итоговый статус"
        if issue := _suite_run_issue(row, runs_dir):
            return f"{label}: {issue}"
        if row["run_id"] in seen:
            return f"{label}: повторяющийся run_id"
        seen.add(row["run_id"])
        counts[status] += 1
    if any(count != suite["counts"][status] for status, count in counts.items()):
        return "сценарии в suite.json не совпадают с итоговыми счётчиками"
    return None


def _suite_artifact_issue(summary, exit_code, cwd, output_root):
    from .suite77 import DEFAULT_OUTPUT_ROOT, SUITE_ID_PATTERN, junit_issue

    suite_id = summary["suite_id"]
    if not SUITE_ID_PATTERN.fullmatch(suite_id) or suite_id.casefold() == "runs":
        return "недопустимый suite_id в итоговой сводке"
    try:
        root = (Path(cwd) / (DEFAULT_OUTPUT_ROOT if output_root is None else output_root)).resolve()
    except (OSError, ValueError, RuntimeError):
        return "не удалось определить корень отчётов"
    folder = root / suite_id
    if Path(summary["suite_dir"]) != folder or Path(summary["runs_dir"]) != root / "runs":
        return "пути итоговой сводки не совпадают с корнем отчётов запроса"

    suite_path, junit_path = folder / "suite.json", folder / "junit.xml"
    for path in (suite_path, junit_path):
        if issue := _artifact_path_issue(path):
            return issue
    try:
        report = json.loads(suite_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "suite.json отсутствует"
    except (OSError, ValueError):
        return "не удалось прочитать suite.json"
    if (not _valid_suite_summary(report, exit_code, suite_id) or report.get("operation") != "suite"
            or type(report.get("schema_version")) is not int or report["schema_version"] != SCHEMA_VERSION
            or summary.keys() - report.keys() or any(report[key] != value for key, value in summary.items())):
        return "suite.json не совпадает с итоговой сводкой"

    try:
        data = junit_path.read_bytes()
    except FileNotFoundError:
        return "junit.xml отсутствует"
    except OSError:
        return "не удалось прочитать junit.xml"
    if sha256_bytes(data) != summary["junit"]["sha256"]:
        return "SHA-256 junit.xml не совпадает с итоговой сводкой"
    if len(data) != summary["junit"]["size_bytes"]:
        return "размер junit.xml не совпадает с итоговой сводкой"
    return _suite_runs_issue(report, root / "runs") or junit_issue(data, report)


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


class Call:
    def __init__(self, request_id, tool, arguments, progress_token):
        self.id, self.tool, self.arguments, self.progress_token = request_id, tool, arguments, progress_token
        self.stop = threading.Event()       # ask the child to stop (run: the cancel file)
        self.withdrawn = threading.Event()  # the client cancelled: no response is sent


class StatusCall(Call):
    def __init__(self, request_id, tool, params, protocol_version):
        # Discard unrelated parameters, including progress tokens.
        super().__init__(request_id, tool, {}, None)
        self.protocol_version = protocol_version
        arguments = params.get("arguments", {})
        if tool in READERS:
            self.arguments = arguments if params.keys() <= {"name", "arguments", "_meta"} else None
            return
        keys = {"run_id"} if tool is RUN_STATUS else set()
        self.valid_arguments = (isinstance(arguments, dict) and arguments.keys() == keys
                                and params.keys() <= {"name", "arguments", "_meta"})
        self.run_id = arguments.get("run_id") if self.valid_arguments else None


class Server:
    def __init__(self, reader, writer, *, child=CHILD, cwd=None, progress_interval=PROGRESS_INTERVAL_S, log=None,
                 offline=False):
        self.reader, self.writer = reader, writer
        self.offline = offline
        self.tools = ({t.name: t for t in PUBLISHED_TOOLS if t.name in {"lint", "project-status", "context"}}
                      if offline else TOOLS_BY_NAME)
        if offline:
            keys = ("tool", "exit_code", "stdout")
            schema = {"type": "object", "additionalProperties": False, "required": list(keys),
                      "properties": {k: OUTPUT_SCHEMA["properties"][k] for k in keys}}
            self.tools["lint"] = Tool("lint", "Модули тестового проекта", ("lint", "--format=json"),
                                      "Проверка файлов по относительным путям в копии.",
                                      [self.tools["lint"].args[0]], read_only=True, output_schema=schema)
        self.child = list(child)
        self.project_root = Path(cwd or os.getcwd()).absolute()
        self.protocol_version = PROTOCOL_VERSIONS[0]
        self.progress_interval = progress_interval
        self.log = log or sys.stderr
        self.state = threading.Lock()
        self.output = threading.Lock()
        self.calls, self.workers = {}, []
        self.broken = False
        self.cancel_dir, self.counter = None, 0
        # Capture the launcher's choice, but don't resolve or open its config
        # during discovery. project-status always checks permission first.
        self.activation = os.environ.get('HARNESS77_LOCAL_CONFIG')
        if self.activation:
            self.child = [sys.executable, '-I', '-B', '-m', 'harness77']

    @cached_property
    def cwd(self):
        # Only CLI calls need a resolved cwd. Discovery and status must not
        # follow a link at the server root before validating the marker.
        return str(self.project_root.resolve())

    def serve(self):
        self._log(f"started {__version__}")
        try:
            for line in self.reader:
                if line.strip():
                    self._handle(line)
        finally:
            self._close()
        return 0

    def _log(self, text):
        if self.offline:
            return
        try:
            print(f"harness77 mcp: {text}", file=self.log, flush=True)
        except (OSError, ValueError):
            pass

    def _send(self, message):
        data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        with self.output:
            if self.broken:
                return
            try:
                self.writer.write(data)
                self.writer.flush()
            except (OSError, ValueError):
                self.broken = True  # The client is gone; finish quietly.

    def _reply(self, request_id, result):
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id, code, message):
        self._send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    def _handle(self, line):
        try:
            message = json.loads(line.decode("utf-8"))
        except ValueError:
            return self._error(None, -32700, "Parse error")
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request: JSON-RPC batches are not supported"
                               if isinstance(message, list) else "Invalid Request")
        method, params = message.get("method"), message.get("params")
        params = {} if params is None else params
        if "id" not in message:
            if isinstance(method, str) and isinstance(params, dict):
                self._notification(method, params)
            return None
        request_id = message["id"]
        if not isinstance(method, str):
            if "result" in message or "error" in message:
                return None  # A response; the server sends no requests.
            return self._error(None, -32600, "Invalid Request")
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            return self._error(None, -32600, "Invalid Request: id must be a string or an integer")
        # The protocol reader alone dispatches requests. Reject a busy id
        # before any immediate reply, session change or Local lookup.
        with self.state:
            busy = request_id in self.calls
        if busy:
            return self._error(request_id, -32600, "Invalid Request: the id is already in use")
        if not isinstance(params, dict):
            return self._error(request_id, -32602, "Invalid params: an object is expected")
        if method == "initialize":
            requested = params.get("protocolVersion")
            self.protocol_version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return self._reply(request_id, {
                "protocolVersion": self.protocol_version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "harness77", "title": "harness77 — 1С 7.7", "version": __version__},
                "instructions": "Только файловые проверки в тестовой копии." if self.offline else INSTRUCTIONS})
        if method == "ping":
            return self._reply(request_id, {})
        if method == "tools/list":
            return self._reply(request_id, {"tools": [tool.describe() for tool in self.tools.values()]})
        if method == "tools/call":
            return self._start(request_id, params)
        self._log(f"method not found: {method}")  # e.g. server/discover of a 2026-07-28 client
        return self._error(request_id, -32601, f"Method not found: {method}")

    def _notification(self, method, params):
        if method == "notifications/cancelled":
            request_id = params.get("requestId")
            if isinstance(request_id, (str, int)) and not isinstance(request_id, bool):
                with self.state:
                    call = self.calls.get(request_id)
                    if call is None:
                        return
                    call.withdrawn.set()
                    call.stop.set()
                if not isinstance(call, StatusCall):
                    self._log(f"request {request_id!r} cancelled by the client: {params.get('reason')}")

    def _start(self, request_id, params):
        name = params.get("name")
        tool = self.tools.get(name) if isinstance(name, str) else None
        if tool is None:
            return self._error(request_id, -32602, "Unknown tool" if self.offline else f"Unknown tool: {name}")
        if tool.command is None:
            return self._schedule(StatusCall(request_id, tool, params, self.protocol_version))
        if self.offline:
            # No owner paths, side inputs, progress tokens or debug logs.
            arguments = params.get("arguments")
            try:
                if not isinstance(arguments, dict) or arguments.keys() != {"paths"}:
                    raise ValueError
                tool.argv(arguments)
                with project_status77._project_root(self.project_root) as root:
                    for name in arguments["paths"]:
                        path = Path(name)
                        if (path.anchor or ".." in path.parts or path.suffix.lower() not in
                                {".1s", ".bsl", ".txt", ".ert", ".md"} or not (root / path).is_file()):
                            raise ValueError
            except Exception:
                return self._reply(request_id, _tool_error("Требуются файлы тестового проекта"))
            return self._schedule(Call(request_id, tool, arguments, None))
        # Explicit arguments do not bypass the live launcher's permission or pin.
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if self.activation:
            # Resolve only omitted arguments. Even an invalid explicit value
            # belongs to Tool.argv's validation, never to the default profile.
            roles = {"run": ("project", "stand"), "suite": ("suite", "stand")}.get(tool.name, ())
            missing = tuple(key for key in roles if key not in arguments) if isinstance(arguments, dict) else ()
            try:
                defaults = project_status77.launcher_defaults(self.project_root, self.activation, missing)
            except project_status77.ConnectionBlocked as error:
                state = "disabled" if error.code == "disabled" else f"blocked ({error.code})"
                return self._reply(request_id, _tool_error(f"{state}: {project_status77.REASONS[error.code]}"))
            if roles and isinstance(arguments, dict):
                arguments = {**defaults, **arguments}
                arguments.setdefault('output_root', str(self.project_root / '.harness77' / 'results'))
        meta = params.get("_meta")
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        return self._schedule(Call(request_id, tool, arguments, token))

    def _schedule(self, call):
        with self.state:
            self.workers = [worker for worker in self.workers if worker.is_alive()]
            self.calls[call.id] = call
            worker = threading.Thread(target=self._run, args=(call,), name=f"harness77-mcp-{call.id}")
            self.workers.append(worker)
        worker.start()
        return None

    def _run(self, call):
        if isinstance(call, StatusCall):
            # File access and profile validation must not stall the protocol reader.
            try:
                if call.tool in READERS:
                    read, failure, code = READERS[call.tool]
                    status = read(self.project_root, self.activation, call.arguments)
                elif call.tool is RUN_STATUS:
                    status = run_status77.read_status(self.project_root, call.run_id, activation=self.activation)
                else:
                    status = project_status77.read_status(self.project_root, self.activation, call.protocol_version,
                                                          valid_arguments=call.valid_arguments)
            except Exception:
                status = (failure(code) if call.tool in READERS else
                          run_status77.status_result("status_unavailable") if call.tool is RUN_STATUS else
                          project_status77.status_result(call.protocol_version, "status_unavailable"))
            result = {"structuredContent": status, "isError": status["code"] is not None,
                      "content": [{"type": "text", "text": json.dumps(status, ensure_ascii=False)}]}
        else:
            try:
                result = self._execute(call)
            except Exception as error:  # A request is never left without an answer.
                result = _tool_error("Операция недоступна" if self.offline else f"{type(error).__name__}: {error}")
        try:
            if not call.withdrawn.is_set():
                self._reply(call.id, result)
        finally:
            with self.state:
                self.calls.pop(call.id, None)

    def _execute(self, call):
        try:
            argv = call.tool.argv(call.arguments)
        except ArgumentError as error:
            return _tool_error(f"{call.tool.name}: {error}")
        cancel_file = self._cancel_path() if call.tool.cancel_file else None
        if cancel_file is not None:
            argv.append(f"--cancel-file={cancel_file}")
        if call.tool.name in ("run", "suite"):
            argv.append("--wait-for-copy")
        env = os.environ.copy()
        env.pop(MCP_PROGRESS_ENV, None)
        markers = {}
        suite_progress = None
        if call.tool.name == "run" and call.progress_token is not None:
            env[MCP_PROGRESS_ENV] = str(cancel_file)
            markers = {phase: cancel_file.with_suffix("." + phase) for phase in RUN_PROGRESS}
        if call.tool.name == "suite" and call.progress_token is not None:
            suite_progress = cancel_file.with_suffix(SUITE_PROGRESS_SUFFIX)
            env[MCP_PROGRESS_ENV] = str(suite_progress)
        self._log(f"{call.tool.name} {argv}")
        started = time.monotonic()
        # Inside an AppContainer the current directory is already pinned. Avoid
        # reopening its parents and the NUL device. communicate() gives the
        # child EOF on a private pipe, never the server's protocol stream.
        isolated = project_status77._appcontainer_cwd(self.project_root)
        cwd = str(self.project_root) if isolated else self.cwd
        process = subprocess.Popen([*self.child, *argv], cwd=None if isolated else cwd,
                                   stdin=subprocess.PIPE if isolated else subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        signalled = False
        progress_at = started + self.progress_interval
        last_progress = -0.001
        seen = set()
        phase_now = None
        scenario_now = None
        suite_offset = 0

        def send_progress(now, detail=None):
            nonlocal progress_at, last_progress
            elapsed = max(round(now - started, 1), round(last_progress + 0.001, 3))
            description = " — ".join(part for part in (scenario_now, detail) if part)
            if description:
                description += ", "
            self._send({"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": call.progress_token, "progress": elapsed,
                                   "message": f"{call.tool.name}: {description}{int(elapsed)} с"}})
            progress_at = now + self.progress_interval
            last_progress = elapsed

        try:
            while True:
                try:
                    stdout, stderr = process.communicate(timeout=POLL_S)
                    finished = True
                except subprocess.TimeoutExpired:
                    finished = False
                if not finished and cancel_file is not None and call.stop.is_set() and not signalled:
                    # Other operations are short and publish new files only: they finish.
                    cancel_file.touch()
                    signalled = True
                    self._log(f"{call.tool.name}: cancel file created")
                if call.progress_token is not None and not call.withdrawn.is_set():
                    now = time.monotonic()
                    if suite_progress is not None:
                        suite_offset, events = read_suite_progress(suite_progress, suite_offset)
                        for event in events:
                            name, index, total = (event.get(key) for key in ("scenario", "index", "total"))
                            phase = event.get("phase")
                            if isinstance(name, str) and type(index) is int and type(total) is int:
                                scenario_now = f"сценарий {index}/{total} «{name}»"
                                phase_now = None
                                send_progress(now)
                            elif scenario_now and isinstance(phase, str) and phase in RUN_PROGRESS:
                                phase_now = phase
                                send_progress(now, RUN_PROGRESS[phase])
                    # Check later checkpoints first to preserve order across concurrent writes.
                    ready = {phase for phase, marker in reversed(markers.items())
                             if phase not in seen and os.path.isfile(marker)}
                    for phase in markers:
                        if phase in ready:
                            seen.add(phase)
                            phase_now = phase
                            send_progress(now, RUN_PROGRESS[phase])
                    if not finished and now >= progress_at:
                        waiting = phase_now in ("copy-waiting", "waiting")
                        send_progress(now, RUN_PROGRESS[phase_now] if waiting else None)
                if finished:
                    break
        finally:
            if cancel_file is not None:
                cancel_file.unlink(missing_ok=True)
            progress_files = [suite_progress] if suite_progress is not None else markers.values()
            for marker in progress_files:
                try:
                    marker.unlink(missing_ok=True)
                except OSError as error:
                    self._log(f"could not remove progress marker {marker.name}: {error}")
        duration = round(time.monotonic() - started, 3)
        exit_code = process.returncode
        self._log(f"{call.tool.name}: exit {exit_code} in {duration} s")
        structured = {"tool": call.tool.name, "argv": argv, "cwd": cwd, "exit_code": exit_code,
                      "stdout": _parse(stdout), "stderr": _parse(stderr), "duration_s": duration}
        if self.offline:
            report = structured["stdout"]
            if not isinstance(report, dict) or "diagnostics" not in report:
                return _tool_error("Модуль недоступен")
            diagnostics = [{key: row[key] for key in ("rule", "line", "column", "severity", "message")}
                           for row in report["diagnostics"]]
            structured = {"tool": "lint", "exit_code": exit_code,
                          "stdout": {"status": report["status"], "diagnostics": diagnostics}}
        content = [{"type": "text", "text": json.dumps(structured, ensure_ascii=False)}]
        is_error = exit_code not in (0, 1)
        if call.tool.name in SUMMARY_CHECKS and not is_error:
            identifier, validate = SUMMARY_CHECKS[call.tool.name]
            is_error = not validate(structured["stdout"], exit_code, call.arguments.get(identifier))
            if is_error:
                content.append({"type": "text", "text": f"{call.tool.name} завершился без корректной итоговой сводки"})
            elif call.tool.name == "suite":
                issue = _suite_artifact_issue(structured["stdout"], exit_code, self.cwd, call.arguments.get("output_root"))
                if issue:
                    is_error = True
                    content.append({"type": "text", "text": f"suite: {issue}"})
        return {"content": content, "structuredContent": structured, "isError": is_error}

    def _cancel_path(self):
        with self.state:
            if self.cancel_dir is None:
                self.cancel_dir = Path(tempfile.mkdtemp(prefix="harness77-mcp-"))
            self.counter += 1
            return self.cancel_dir / f"cancel-{self.counter}"

    def _close(self):
        """The client closed stdin: stop runs, let short calls finish, answer while it reads."""
        with self.state:
            calls, workers = list(self.calls.values()), list(self.workers)
        for call in calls:
            call.stop.set()
        if calls:
            self._log(f"input closed; waiting for {len(calls)} call(s)")
        for worker in workers:
            worker.join()
        if self.cancel_dir is not None:
            try:
                self.cancel_dir.rmdir()
            except OSError:
                pass
        self._log("stopped")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 mcp", allow_abbrev=False,
                                     description="MCP-сервер на stdio: операции harness77 как инструменты")
    parser.add_argument("--offline", action="store_true", help="Ограничить набор инструментов тестовой копии")
    args = parser.parse_args(argv)
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr  # A stray print must never reach the protocol channel.
    return Server(reader, writer, offline=args.offline).serve()
