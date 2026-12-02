"""Generate the native 1C 7.7 form events for declarative tabs."""

import re

from .ert_module import ErtError
from .lint77 import CLOSE, DECL, Source, module_variables, parse

OPEN = {"приоткрытии", "onopen"}
SELECT = {"привыборезакладки", "ontabctrlposchanged"}
TAB_API = {"закладки", "tabctrl", "использоватьзакладки", "tabctrlstate"}
NEWLINE = "\r\n"


def _literal(value):
    return '"' + value.replace('"', '""') + '"'


def _after_vars(tokens, start):
    """Return the first token after leading module or local variable declarations."""
    while start < len(tokens) and tokens[start].key in ("перем", "var"):
        for index in range(start + 1, len(tokens)):
            token = tokens[index]
            if token.text == ";":
                start = index + 1
                break
            if token.key in CLOSE or token.key in DECL:
                raise ErtError(f"form.tabs: объявление Перем в строке {tokens[start].line} без точки с запятой")
        else:
            raise ErtError(f"form.tabs: объявление Перем в строке {tokens[start].line} без точки с запятой")
    return start


def _insert_at(text, line_starts, token, lines):
    code = NEWLINE.join(lines) + NEWLINE
    if token is None:
        return len(text), (NEWLINE if text and not text.endswith(("\r", "\n")) else "") + code
    start = line_starts[token.line - 1]
    offset = start + token.column - 1
    if not text[start:offset].strip():
        return start, code
    return offset, NEWLINE + code


def build_module(text, tabs):
    if text is None:
        raise ErtError("form.tabs: для вкладок нужен модуль формы")
    parsed = parse(Source("form", "form", text))
    for diagnostic in parsed.diagnostics:
        if diagnostic.rule in ("L7701", "L7702", "L7703") and diagnostic.severity == "error":
            raise ErtError(f"form.tabs: ошибка в модуле формы, строка {diagnostic.line}: {diagnostic.message}")
    tokens = parsed.tokens
    variables = module_variables(parsed)
    if (SELECT & (parsed.symbols.keys() | variables.keys())
            or any(previous.text == "." and token.key in TAB_API for previous, token in zip(tokens, tokens[1:]))):
        raise ErtError("form.tabs: модуль уже управляет вкладками")

    init = ["    Форма.ИспользоватьЗакладки(1);"]
    for tab in tabs:
        value = _literal(",".join(tab["layers"]))
        init.append(f"    Форма.Закладки.ДобавитьЗначение({value}, {_literal(tab['caption'])});")
    init.append(f"    Форма.ИспользоватьСлой({_literal(','.join(tabs[0]['layers']))}, 2);")
    events = [
        "Процедура ПриВыбореЗакладки(НомерЗакладки, СлоиЗакладки)",
        "    Форма.ИспользоватьСлой(СлоиЗакладки, 2);",
        "КонецПроцедуры",
        "",
    ]

    opening = [(end, symbol) for end, symbol in parsed.declarations.values()
               if symbol.token.key in OPEN and not symbol.forward]
    line_starts = [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", text))]
    edits = []
    if opening:
        if len(opening) != 1 or opening[0][1].kind != "procedure":
            raise ErtError("form.tabs: нужен один обработчик ПриОткрытии в виде процедуры")
        body = _after_vars(tokens, opening[0][0])
        edits.append(_insert_at(text, line_starts, tokens[body], init))
    else:
        if OPEN & variables.keys():
            raise ErtError("form.tabs: имя обработчика ПриОткрытии занято переменной")
        events += ["Процедура ПриОткрытии()", *init, "КонецПроцедуры", ""]

    first = _after_vars(tokens, 0)
    edits.append(_insert_at(text, line_starts, tokens[first] if first < len(tokens) else None, events))
    for offset, code in sorted(edits, reverse=True):
        text = text[:offset] + code + text[offset:]
    return text
