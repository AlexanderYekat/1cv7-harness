"""Build 1C++ ActiveX factories for named text controls (STATIC)."""

import re

from .ert_module import ErtError
from .form_tabs77 import _after_vars, _insert_at
from .lint77 import Source, module_variables, parse


_PROGID = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z0-9_]+)+")
_IDENTIFIER = re.compile(r"[A-Za-zА-Яа-яЁё_][A-Za-zА-Яа-яЁё_0-9]*")


def validate(item, version, where):
    """Check every fragment that will appear in generated 1C code."""
    if version < 3 or item.get("class") != "STATIC":
        raise ErtError(f"{where}: activex поддерживается с версии 3 для элементов STATIC")
    name = item.get("identifier")
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name) or item.get("formula"):
        raise ErtError(f"{where}: activex требуется именованный элемент STATIC без формулы")
    options = item["activex"]
    if not isinstance(options, dict) or set(options) != {"progid", "factory"}:
        raise ErtError(f"{where}.activex: нужны ровно progid и factory")
    for key, pattern in (("progid", _PROGID), ("factory", _IDENTIFIER)):
        value = options[key]
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise ErtError(f"{where}.activex.{key}: недопустимое имя {value!r}")


def build_module(text, bindings, used_names):
    if text is None:
        raise ErtError("activex: для фабрики нужен модуль формы")
    parsed = parse(Source("form", "form", text))
    for diagnostic in parsed.diagnostics:
        if diagnostic.rule in ("L7701", "L7702", "L7703") and diagnostic.severity == "error":
            raise ErtError(f"activex: ошибка в модуле формы, строка {diagnostic.line}: {diagnostic.message}")
    used = set(parsed.symbols) | set(module_variables(parsed)) | used_names
    lines = []
    for name, options in bindings:
        factory, progid = options["factory"], options["progid"]
        if factory.casefold() in used:
            raise ErtError(f"activex: имя фабрики {factory!r} уже занято")
        used.add(factory.casefold())
        lines += [
            f"Функция {factory}()",
            "    Перем Контейнер;",
            '    Контейнер = СоздатьОбъект("АктивИкс");',
            f'    Контейнер.УстановитьАтрибут(Форма, "{name}");',
            f'    СозданныйОбъект = Контейнер.СоздатьЭУ("{progid}");',
            "    Контейнер.ОбработкаСобытий = 1;",
            "    Возврат Контейнер;",
            "КонецФункции",
            "",
        ]
    line_starts = [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", text))]
    first = _after_vars(parsed.tokens, 0)
    token = parsed.tokens[first] if first < len(parsed.tokens) else None
    offset, code = _insert_at(text, line_starts, token, lines)
    return text[:offset] + code + text[offset:]
