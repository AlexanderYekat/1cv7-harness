"""Space simple assignments in an inclusive line range of a 7.7 module."""

import argparse
import codecs
import json
from pathlib import Path
import re

from . import lint77
from .artifacts import _decode
from .ert_module import ErtError


def format_selection(raw, first, last, *, encoding="auto", routine_suffix=None):
    if encoding not in ("auto", "utf-8", "cp1251"):
        raise ValueError("Допустимы UTF-8 и CP1251")
    try:
        text, codec = _decode(raw, encoding)
    except ErtError as error:
        raise ValueError(str(error)) from error
    if codec == "utf-16":
        raise ValueError("Допустимы UTF-8 и CP1251")
    if codec == "utf-8" and raw.startswith(codecs.BOM_UTF8):
        codec = "utf-8-sig"
    if text.encode(codec) != raw:
        raise ValueError("Кодировка не сохраняет исходные байты")
    # lex reports positions after newline normalization. Keep the actual
    # delimiters, including mixed ones, and edit only gaps between tokens.
    starts = [0] + [m.end() for m in re.finditer(r"\r\n?|\n", text)]
    lines = len(starts) - int(starts[-1] == len(text))
    if not 1 <= first <= last <= lines:
        raise ValueError(f"Недопустимый диапазон строк, в модуле {lines}")
    parsed = lint77.parse(lint77.Source("", "", text))
    for diagnostic in parsed.diagnostics:
        if diagnostic.severity == "error":
            raise ValueError(f"{diagnostic.rule}, строка {diagnostic.line}: {diagnostic.message}")
    violations = []
    if routine_suffix is not None:
        if not re.fullmatch(r"\w+", routine_suffix):
            raise ValueError("Ожидался непустой суффикс имени подпрограммы")
        for _, symbol in parsed.declarations.values():
            if not symbol.name.casefold().endswith(routine_suffix.casefold()):
                violations.append({"name": symbol.name, "line": symbol.token.line,
                                   "column": symbol.token.column, "expected_suffix": routine_suffix})

    tokens = parsed.tokens
    chunks, changes, cursor = [], [], 0
    for i, name in enumerate(tokens):
        if (not first <= name.line <= last or name.kind != "id" or name.key in lint77.KEYWORDS
                or i in parsed.header_tokens or i + 2 >= len(tokens)):
            continue
        prev = tokens[i-1] if i and i-1 not in parsed.header_tokens else None
        if not parsed.starts_statement(i, prev):
            continue
        op, value = tokens[i+1:i+3]
        if op.text != "=" or value.line != name.line or value.text in (";", "=", "<", ">"):
            continue
        start = starts[name.line-1] + name.column - 1 + len(name.text)
        end = starts[value.line-1] + value.column - 1
        gap = text[start:end]
        if gap == " = " or not re.fullmatch(r"[ \t]*=[ \t]*", gap):
            continue
        chunks.extend((text[cursor:start], " = "))
        cursor = end
        changes.append({"line": op.line, "column": op.column})
    chunks.append(text[cursor:])
    return "".join(chunks).encode(codec), {"encoding": codec, "changes": changes, "violations": violations}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 format-selection", allow_abbrev=False)
    parser.add_argument("source", type=Path)
    parser.add_argument("--lines", required=True, metavar="FIRST:LAST", help="Строки с 1, включительно")
    parser.add_argument("--encoding", choices=("auto", "utf-8", "cp1251"), default="auto")
    parser.add_argument("--routine-suffix", help="Проверить имена всех функций и процедур модуля")
    parser.add_argument("--output", type=Path, help="Новый файл. Без параметра только показать изменения")
    args = parser.parse_args(argv)
    try:
        first, last = map(int, args.lines.split(":"))
        result, report = format_selection(args.source.read_bytes(), first, last, encoding=args.encoding,
                                          routine_suffix=args.routine_suffix)
        if args.output:
            with args.output.open("xb") as stream:
                stream.write(result)
        code = int(bool(report["violations"]))
        report.update(status="failed" if code else "passed", output=str(args.output) if args.output else None)
    except (OSError, ValueError) as error:
        report, code = {"status": "blocked", "reason": str(error)}, 2
    print(json.dumps(dict(schema_version=1, operation="format-selection", **report), ensure_ascii=False))
    return code
