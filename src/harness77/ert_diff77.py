"""Review the extracted module and form of two external reports."""

import argparse
from collections import Counter
from difflib import unified_diff
from itertools import accumulate
import json
from pathlib import Path
import struct
import sys

from . import artifacts, form77, lint77
from .ert_module import DIALOG_STREAM, ErtError, decode_dialog, decompress_module
from .metadata77 import Metadata
from .report77 import BLOCKED, FAILED, PASSED, exit_code


def _read(path):
    path, data = artifacts._input(path)
    try:
        compound, module, _ = artifacts._container(data)
        source = decompress_module(compound.read_stream(module)).decode("cp1251")
        form, controls = None, {}
        if any(entry.object_type == 2 and entry.name == DIALOG_STREAM for entry in compound.directory_entries):
            dialog = decode_dialog(compound.read_stream(form77.dialog_entry(compound)))
            description = form77.describe(dialog, Metadata.of_ert(compound))
            form = description["form"]
            for item in description["controls"]:
                if item["id"] in controls:
                    raise ErtError(f"Повторный ID элемента формы {item['id']}")
                controls[item["id"]] = item
    except (ErtError, ValueError, IndexError, struct.error, RuntimeError) as exc:
        raise ErtError(f"{path}: {exc}") from exc
    return source.replace("\r\n", "\n").replace("\r", "\n"), form, controls, (path, data)


def _routines(text):
    parsed = lint77.parse(lint77.Source("module.1s", "module", text))
    tokens = parsed.tokens
    ends = {begin: end for begin, end, symbol in lint77.scopes(parsed) if symbol is not None}
    declarations = list(parsed.declarations)
    offsets = list(accumulate((len(line) + 1 for line in text.split("\n")), initial=0))
    routines, occurrences = {}, Counter()
    for index, start in enumerate(declarations):
        body, symbol = parsed.declarations[start]
        next_start = declarations[index + 1] if index + 1 < len(declarations) else len(tokens)
        stop = body if symbol.forward else min(ends[body] + 1, next_start)
        opening, closing = tokens[start], tokens[stop - 1]
        begin = offsets[opening.line - 1] + opening.column - 1
        end = offsets[closing.line - 1] + closing.column - 1 + len(closing.text)
        key = (symbol.token.key, symbol.forward)
        occurrences[key] += 1
        routines[(*key, occurrences[key])] = (text[begin:end], {
            "name": symbol.name, "kind": symbol.kind, "forward": symbol.forward,
            "line": opening.line, "column": opening.column,
        })
    return routines


def _module_changes(before, after):
    if before == after:
        return {"routines": [], "diff": []}
    old, new = _routines(before), _routines(after)
    routines = []
    for key in old.keys() | new.keys():
        old_text, old_info = old.get(key, (None, None))
        new_text, new_info = new.get(key, (None, None))
        if old_text != new_text:
            routines.append({"before": old_info, "after": new_info})
    def position(row):
        declaration = row["after"] or row["before"]
        return row["after"] is None, declaration["line"], declaration["column"]

    routines.sort(key=position)
    diff = unified_diff(before.split("\n"), after.split("\n"),
                        fromfile="before/module.1s", tofile="after/module.1s", lineterm="")
    return {"routines": routines, "diff": list(diff)}


def _properties(before, after):
    if before is None or after is None:
        if before != after:
            yield {"property": None, "before": before, "after": after}
        return
    for name in sorted(before.keys() | after.keys()):
        if before.get(name) != after.get(name):
            yield {"property": name, "before": before.get(name), "after": after.get(name)}


def compare_erts(before_path, after_path):
    before, old_form, old_controls, old_input = _read(before_path)
    after, new_form, new_controls, new_input = _read(after_path)
    module = _module_changes(before, after)
    form = list(_properties(old_form, new_form))
    common = old_controls.keys() & new_controls.keys()
    old_order = [number for number in old_controls if number in common]
    new_order = [number for number in new_controls if number in common]
    if old_order != new_order:
        form.append({"property": "control_order", "before": old_order, "after": new_order})
    controls = []
    for number in sorted(old_controls.keys() | new_controls.keys()):
        old, new = old_controls.get(number), new_controls.get(number)
        caption = (new or old)["caption"]
        controls.extend({"id": number, "caption": caption, **change} for change in _properties(old, new))
    inputs = [old_input, new_input]
    artifacts._unchanged(inputs)
    return {"schema_version": 1, "tool": "harness77", "operation": "ert-diff",
            "status": FAILED if module["diff"] or form or controls else PASSED,
            **{side: {"path": str(path), "sha256": artifacts.sha256(data)}
               for side, (path, data) in zip(("before", "after"), inputs)},
            "module": module, "form": form, "controls": controls}


def _text(report):
    for change in report["module"]["routines"]:
        old, new = change["before"], change["after"]
        routine = new or old
        kind = {"procedure": "Процедура", "function": "Функция"}[routine["kind"]]
        forward = " (Далее)" if routine["forward"] else ""
        left = str(old["line"]) if old else "∅"
        right = str(new["line"]) if new else "∅"
        yield f"{kind} {routine['name']}{forward}, строки {left} → {right}"
    yield from report["module"]["diff"]
    for change in report["form"] + report["controls"]:
        title = "Форма"
        if "id" in change:
            caption = json.dumps(change["caption"], ensure_ascii=False)
            title = f"Элемент {change['id']} {caption}"
        if change["property"] is not None:
            title += f" / {change['property']}"
        before, after = (json.dumps(change[side], ensure_ascii=False) for side in ("before", "after"))
        yield f"{title}: {before} → {after}"


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 ert-diff", allow_abbrev=False,
                                     description="Сравнивает модуль и форму двух ERT.")
    parser.add_argument("before", type=Path, help="Исходная ERT")
    parser.add_argument("after", type=Path, help="Новая ERT")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        report = compare_erts(args.before, args.after)
    except (OSError, ValueError, ErtError, RuntimeError) as exc:
        error = {"schema_version": 1, "tool": "harness77", "operation": "ert-diff", "status": BLOCKED,
                 "error": str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == "json" else f"ert-diff: {exc}", file=sys.stderr)
        return exit_code(BLOCKED)
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for line in _text(report):
            print(line)
    return exit_code(report["status"])
