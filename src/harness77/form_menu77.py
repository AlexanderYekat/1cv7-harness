"""Inspect and edit a literal СписокЗначений initializer in an extracted form module."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

from .artifacts import _destination, _input, _publish
from .ert_module import ErtError
from .lint77 import CLOSE, Source, Token, parse


@dataclass
class Initializer:
    items: list[dict]
    start: Token
    end: Token
    calls: list[tuple[Token, Token]]


def _source_item(args, name):
    if len(args) not in (1, 3) or (len(args) == 3 and (args[1].text != "," or args[2].kind != "string")):
        raise ValueError(f"{name}: ожидается значение и необязательное строковое представление")
    value = args[0]
    if value.kind == "number" and re.fullmatch("[0-9]+", value.text):
        item = {"value": int(value.text)}
    elif value.kind == "string":
        item = {"value": value.text[1:-1].replace('""', '"')}
    else:
        raise ValueError(f"{name}: ожидается строковый литерал или целое неотрицательное число")
    if len(args) == 3:
        item["caption"] = args[2].text[1:-1].replace('""', '"')
    return item


def _initializer(text, name, procedure):
    parsed = parse(Source("form", "form", text))
    errors = [d for d in parsed.diagnostics if d.rule in ("L7701", "L7702", "L7703") and d.severity == "error"]
    if errors:
        raise ValueError(errors[0].message)
    tokens = parsed.tokens
    key = name.casefold()
    scope = None
    wanted_scope = procedure.casefold() if procedure else None
    starts, additions = [], []
    for i, token in enumerate(tokens):
        if i in parsed.declarations:
            _, symbol = parsed.declarations[i]
            if not symbol.forward:
                scope = symbol.name.casefold()
        if CLOSE.get(token.key) in ("procedure", "function") and i not in parsed.header_tokens:
            scope = None
        if scope != wanted_scope or token.key != key or (i and tokens[i - 1].text == "."):
            continue
        tail = [t.key for t in tokens[i + 1:i + 7]]
        if (len(tail) == 6 and tail[0] == "=" and tail[1] in ("создатьобъект", "createobject")
                and tail[2] == "(" and tail[3] in ('"списокзначений"', '"valuelist"') and tail[4:] == [")", ";"]):
            starts.append(i)
        if tail[:2] in ([".", "добавитьзначение"], [".", "addvalue"]):
            additions.append(i)
    if len(starts) != 1:
        raise ValueError(f"{name}: требуется одно создание СписокЗначений в выбранной области, найдено {len(starts)}")

    cursor = starts[0] + 7
    block = Initializer([], tokens[starts[0]], tokens[cursor - 1], [])
    for start in additions:
        end = parsed.pairs.get(start + 3)
        if (start != cursor or end is None or end + 1 >= len(tokens) or tokens[end + 1].text != ";"
                or tokens[end + 1].line != tokens[start].line):
            raise ValueError(f"{name}: поддерживается последовательный блок однострочных ДобавитьЗначение")
        block.items.append(_source_item(tokens[start + 4:end], name))
        block.calls.append((tokens[start], tokens[end + 1]))
        cursor = end + 2
    return block


def _literal(value):
    if type(value) is int and value >= 0:
        return str(value)
    if not isinstance(value, str) or any(c in value for c in "\0\r\n"):
        raise ValueError("Значение пункта должно быть строкой или целым неотрицательным числом")
    value.encode("cp1251")
    return '"' + value.replace('"', '""') + '"'


def replace_items(text, name, procedure, items):
    block = _initializer(text, name, procedure)
    if not isinstance(items, list):
        raise ValueError("Ожидается JSON-массив пунктов")
    # Match the 1C lexer's CR/LF line numbers even when a quoted string contains a form feed.
    lines = re.split(r"(?<=\n)|(?<=\r)(?!\n)", text)
    first = block.start.line - 1
    last = block.calls[-1][1].line - 1 if block.calls else first
    first_line = lines[first]
    indent = first_line[:block.start.column - 1]
    newline = re.search(r"\r\n|\r|\n", first_line)
    eol = newline.group() if newline else "\n"
    method = "AddValue" if "createobject" in first_line.casefold() else "ДобавитьЗначение"
    new = []
    for item in items:
        if (not isinstance(item, dict) or set(item) not in ({"value"}, {"value", "caption"})
                or ("caption" in item and not isinstance(item["caption"], str))):
            raise ValueError('Каждый пункт требует value и допускает строку caption')
        args = ", ".join(_literal(item[k]) for k in ("value", "caption") if k in item)
        new.append(f"{indent}{block.start.text}.{method}({args});")
    if block.items == items:
        return text
    if (indent.strip() or block.end.line != block.start.line or first_line[block.end.column:].strip()
            or any(begin.line != first + n + 2 or lines[begin.line - 1][:begin.column - 1].strip()
                   or lines[end.line - 1][end.column:].strip() for n, (begin, end) in enumerate(block.calls))):
        raise ValueError("Для замены строки инициализации должны быть отдельными, подряд и без комментариев")
    ending = eol if lines[last].endswith(("\r", "\n")) else ""
    return "".join(lines[:first]) + eol.join([first_line.rstrip("\r\n"), *new]) + ending + "".join(lines[last + 1:])


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 form-menu", description=__doc__, allow_abbrev=False)
    parser.add_argument("module", type=Path, help="Модуль формы .1s в UTF-8 из md-extract")
    parser.add_argument("--list", dest="name", required=True, help="Имя переменной СписокЗначений")
    parser.add_argument("--procedure", help="Имя процедуры или функции. По умолчанию используется тело модуля")
    parser.add_argument("--items", type=Path, help="JSON-массив пунктов в нужном порядке")
    parser.add_argument("--output", type=Path, help="Новый файл .1s для md-build")
    args = parser.parse_args(argv)
    if bool(args.items) != bool(args.output):
        parser.error("--items и --output задаются вместе")
    try:
        module, raw = _input(args.module)
        text = raw.decode("utf-8-sig")
        if args.items is None:
            result = _initializer(text, args.name, args.procedure).items
        else:
            spec, data = _input(args.items)
            items = json.loads(data.decode("utf-8-sig"))
            updated = replace_items(text, args.name, args.procedure, items)
            encoding = "utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8"

            def verify(disk):
                if _initializer(disk.decode(encoding), args.name, args.procedure).items != items:
                    raise ValueError("Повторное чтение списка дало другие пункты")

            result = _publish(_destination(args.output), updated.encode(encoding), verify, [(module, raw), (spec, data)])
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, ErtError) as error:
        print(f"form-menu: {error}", file=sys.stderr)
        return 2
