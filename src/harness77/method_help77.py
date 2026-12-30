"""Owner-specific method lookup in the packaged 7.7 reference and pinned add-in sources."""

import argparse
from copy import deepcopy
from functools import lru_cache
import json
import re

from . import catalog77, project_status77


OUTPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "tool": {"const": "method-help"}, "schema_version": {"const": 1},
        "status": {"enum": ["found", "ambiguous", "unsupported", "blocked"]},
        "code": {"type": ["string", "null"]}, "platform_checked": {"const": False},
        "matches": {"type": "array", "items": {"type": "object"}},
    },
}
OUTPUT_SCHEMA["required"] = list(OUTPUT_SCHEMA["properties"])

# Method tables in the archives identified by third_party/manifest.json.
# The source version says nothing about the DLL installed on a particular stand.
ADDINS = (
    ("1С++", "2.5.0.7", "ВыполняемыйМодуль", "Source/ExecuteModule.cpp",
     "b43f0dad2803c2dd9aefaf175da368659b8d2ced732eca90a02a24bc7bfbeeb4", (
         (28, "УстановитьМодуль", "AssignSource", 1),
         (30, "КомпилироватьМодуль", "Compile", 0),
         (31, "ВыполнитьМодуль", "Execute", 0),
     )),
    ("FormEx", "2.0.5.197", "Сервис", "FormEx/Service.cpp",
     "d7bf9522c13d4ebf72414eba43dbff3bba649d2954721c43016248fe4b5622f4", (
         (287, "ДобавитьГлобальныйМодуль", "AddGlobalModule", 1),
         (288, "УдалитьГлобальныйМодуль", "DeleteGlobalModule", 1),
         (298, "ВыгрузитьВнешнююКомпоненту", "UnLoadAddIn", 1),
     )),
)

EXAMPLES = {
    ("Список значений", "ДобавитьЗначение"): ('Список77.ДобавитьЗначение(1, "Первый");',
                                              "examples/combo-check/module.1s", 18),
    ("ВыполняемыйМодуль", "КомпилироватьМодуль"): ("М77.Compile()", "research/platform77/probe_ole77.py", 124),
    ("ВыполняемыйМодуль", "ВыполнитьМодуль"): ("М77.Execute()", "research/platform77/probe_ole77.py", 125),
}


def _owner(item):
    if item["kind"] == "global_function":
        return "ГлобальныйКонтекст"
    folder = item["folder"]
    # Preserve subcontexts such as the document's form and the form of its journal.
    if "Объект ''Форма''" in folder:
        return "ЭлементДиалога" if folder.endswith("элементов диалога") else "Форма"
    if "ОбластиТаблицы" in folder:
        return "ОбластьТаблицы"
    if "СекцииТаблицы" in folder:
        return "СекцияТаблицы"
    return folder.split("/Методы", 1)[0]


@lru_cache(maxsize=1)
def _catalog():
    data = catalog77.load_packaged()
    groups = {}
    for item in data["items"]:
        if item["kind"] not in ("method", "global_function") or not item["name_ru"]:
            continue
        # Several syntax helper entries describe variants of the same call.
        key = (_owner(item), item["folder"], item["name_ru"], item["name_en"], item["components"])
        groups.setdefault(key, set()).update(item["params"])
    index = {}

    def add(owner, ru, en, counts, source, flags=None):
        row = dict(owner=owner, name=ru, name_en=en, source=source, component_flags=flags,
                   availability="not_checked", signatures=[])
        for count in sorted(counts, key=lambda n: -1 if n is None else n):
            args = "..." if count is None else ", ".join(f"arg{i+1}" for i in range(count))
            row["signatures"].append(dict(text=f"{ru}({args})", params=count))
        if (owner, ru) in EXAMPLES:
            text, file, line = EXAMPLES[owner, ru]
            row["example"] = dict(text=text, file=file, line=line)
        for name in {ru.casefold(), (en or ru).casefold()}:
            index.setdefault(name, []).append(row)

    for (owner, folder, ru, en, flags), counts in groups.items():
        add(owner, ru, en, counts, dict(kind="platform", version=data["platform_version"],
                                      folder=folder, **data["sources"][0]), flags)
    for component, version, owner, file, archive, methods in ADDINS:
        for line, ru, en, count in methods:
            add(owner, ru, en, [count], dict(kind="addin", component=component, version=version,
                                             name=file, line=line, archive_sha256=archive))
    return index


def find(name, owner=None):
    """Keep overloads and aliases separate by owner. Callers must not mutate cached entries."""
    rows = _catalog().get(name.casefold(), ())
    return [row for row in rows if not owner or
            row["owner"].replace(" ", "").casefold() == owner.replace(" ", "").casefold()]


def result(code=None, matches=()):
    status = "blocked" if code else "ambiguous" if len(matches) > 1 else "found" if matches else "unsupported"
    return dict(tool="method-help", schema_version=1, code=code, platform_checked=False,
                status=status, matches=deepcopy(list(matches)))


def read_help(root, activation, arguments):
    if (not isinstance(arguments, dict) or arguments.keys() - {"name", "owner"}
            or not isinstance(arguments.get("name"), str)
            or not re.fullmatch(r"[^\W\d]\w{0,127}", arguments["name"])
            or "owner" in arguments and (not isinstance(arguments["owner"], str)
                                         or not 0 < len(arguments["owner"].strip()) <= 256)):
        return result("invalid_arguments")
    try:
        # The packaged catalog needs no project. An activated launcher still
        # requires a live marker and matching package version for every call.
        if activation:
            project_status77.launcher_defaults(root, activation, ())
        return result(matches=find(**arguments))
    except project_status77.ConnectionBlocked as exc:
        return result(exc.code)
    except (OSError, ValueError, KeyError, TypeError):
        return result("catalog_unavailable")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 method-help", description=__doc__)
    parser.add_argument("name")
    parser.add_argument("--owner")
    args = vars(parser.parse_args(argv))
    report = read_help(None, None, {k: v for k, v in args.items() if v is not None})
    print(json.dumps(report, ensure_ascii=False))
    return 2 if report["code"] else 0
