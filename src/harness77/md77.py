"""Modules of a 1Cv7.MD as named files: extract them, build a new 1Cv7.MD (task 021).

A module of the configuration is the stream ``MD Programm text`` of its folder: raw
DEFLATE of Windows-1251 text, as in an ERT (task 020 read all 992 of base-for-test).
Its file is named by the object it belongs to (``Metadata.module_object``): the global
module, a document's module and form, a catalog's element, group and list forms, a
journal's list forms, a report's or a processing's form. A folder without a named
object goes to Прочие under its own name; ``TypedText/UserHelp_*`` are descriptions,
not code, and stay out.

A build replaces only the modules whose text differs from the template's and keeps
every other stream, the metadata included, byte for byte: the data dictionary of a
base follows its metadata, and a module change leaves the metadata alone. With the
index of an extraction, a module the template changed after it is refused rather than
silently overwritten.

The dialog of a form (task 022) is described next to its module, ``<module>.json`` in the
harness77-form schema of the ERT forms (tasks 008, 011–013); a build rebuilds the dialog of a
description that differs from the template's and checks it in the configuration's context:
its metadata name and number the kinds, the built global module's exports are callable, and a
field named after an attribute of the form's object is that attribute's field. The
description carries the hash of the dialog it was made from, so a stale one is refused.
"""

import argparse
from dataclasses import dataclass
from functools import cache
import json
import os
from pathlib import Path
import re
import shutil
import struct
import sys
import tempfile

from .artifacts import _decode, _destination, _input, _publish, _unchanged, sha256
from .ert_module import (CompoundFile, DIALOG_STREAM, ErtError, MODULE_STREAM, compress_module, decode_dialog,
                         decompress_module, normalize_newlines)
from .form77 import gallery_picture_ids
from .lint77 import cfb_paths
from .metadata77 import Metadata, STREAM
from . import schema77
from .report77 import publish_with_retry

INDEX = "modules.json"
FORMAT = "harness77-md-modules"
# Version 2 (task 022) adds the forms; a version 1 index (task 021) is still read.
INDEX_VERSION, INDEX_VERSIONS = 2, (1, 2)
SUFFIX = ".1s"
FORM_SUFFIX = ".json"
GLOBAL = "TypedText/ModuleText_Number1/" + MODULE_STREAM
OTHER = "Прочие"
# <folder>/<kind>_Number<n>[/WorkBook]/MD Programm text, as every module of base-for-test and Торговля+Склад.
PATH = re.compile(r"(\w+)/(\w+?)_Number(\d+)(/WorkBook)?/" + MODULE_STREAM + r"\Z")
# The file of a form module by its folder; a list form adds the form's name.
FORMS = {"Document": "Форма", "Subconto": "ФормаЭлемента", "SubFolder": "ФормаГруппы",
         "SubList": "ФормаСписка", "Journal": "ФормаСписка", "Report": "Форма", "CalcVar": "Форма"}
LISTS = ("SubList", "Journal")
# Catalog lists need the owner's hierarchy depth. Element, group and document forms bind object fields.
OBJECT_FORMS = ("Document", "Subconto", "SubFolder", "SubList")
IDENTIFIER = re.compile(r"[^\W\d]\w*\Z")


@dataclass
class Module:
    file: str           # the file in the layout, with "/"
    path: str           # the stream in 1Cv7.MD
    entry_id: int
    object: str | None  # "Документ.Доверенность"; None for the global module and Прочие
    module: str | None  # "МодульДокумента", "Форма", "ФормаСписка.Основная"…
    raw: bytes          # the text in Windows-1251 as stored

    def public(self):
        return {"file": self.file, "path": self.path, "object": self.object, "module": self.module,
                "sha256": sha256(self.raw)}


@dataclass
class Form:
    file: str            # the description in the layout, with "/"
    module_file: str     # the file of its module
    path: str            # the Dialog Stream in 1Cv7.MD
    module_path: str     # the stream of its module
    entry_id: int
    object: str | None   # as Module.object
    module: str | None   # as Module.module
    owner: tuple | None  # (class, name) of the document or catalog that owns the form
    payload: bytes       # the stream as stored
    text: str            # the dialog text

    def public(self):
        return {"file": self.file, "path": self.path, "object": self.object, "module": self.module,
                "dialog_sha256": sha256(self.text.encode("cp1251"))}


def module_file(path, metadata):
    """(file, object, module) of a module stream, or None for a description (UserHelp)."""
    if path == GLOBAL:
        return "ГлобальныйМодуль" + SUFFIX, None, "ГлобальныйМодуль"
    match = PATH.match(path)
    if match is None:
        return f"{OTHER}/{path[:-len(MODULE_STREAM) - 1].replace('/', '.')}{SUFFIX}", None, None
    top, folder, number, workbook = match[1], match[2], int(match[3]), bool(match[4])
    if top == "TypedText" and folder == "UserHelp":
        return None
    found = kind = None
    if top == "TypedText" and folder == "Transact" and not workbook:
        found, kind = metadata.module_object("Transact", number), "МодульДокумента"
    elif top == folder and workbook and folder in FORMS:
        found, kind = metadata.module_object(folder, number), FORMS[folder]
    if found is not None and folder in LISTS:
        kind = f"{kind}.{found[2]}" if found[2] and IDENTIFIER.match(found[2]) else None
    if found is None or kind is None or not IDENTIFIER.match(found[1]):
        return f"{OTHER}/{folder}_Number{number}{SUFFIX}", None, None
    cls, name, _ = found
    return f"{cls}/{name}/{kind}{SUFFIX}", f"{cls}.{name}", kind


def _module_entries(compound, metadata):
    paths = cfb_paths(compound)
    for entry in compound.directory_entries:
        if entry.object_type != 2 or entry.name != MODULE_STREAM or entry.entry_id not in paths:
            continue
        path = paths[entry.entry_id]
        named = module_file(path, metadata)
        if named is not None:
            yield entry, path, named


def _module_bytes(compound, entry, path):
    raw = decompress_module(compound.read_stream(entry))
    try:
        raw.decode("cp1251")
    except UnicodeDecodeError as error:
        raise ErtError(f"Модуль {path} не декодируется как Windows-1251: {error}") from None
    return raw


def read_modules(compound, metadata):
    """The modules of a 1Cv7.MD in directory order; refuses an unreadable one or a repeated file."""
    modules, seen = [], {}
    for entry, path, named in _module_entries(compound, metadata):
        raw = _module_bytes(compound, entry, path)
        file, owner, kind = named
        if file.casefold() in seen:
            raise ErtError(f"Модули {seen[file.casefold()]} и {path} получили один файл {file}")
        seen[file.casefold()] = path
        modules.append(Module(file, path, entry.entry_id, owner, kind, raw))
    return modules


def read_module(md, address):
    """Read one named module from the same layout as md-extract."""
    if not all(IDENTIFIER.fullmatch(part) for part in address.split(".")):
        raise ErtError(f"Ожидается имя модуля через точку: {address}")
    wanted = address.casefold()
    md, data = _input(md)
    metadata = Metadata(data, md)
    compound = CompoundFile(data)
    matches = []
    for entry, path, (_, owner, kind) in _module_entries(compound, metadata):
        if kind is None:
            continue
        logical_name = f"{owner}.{kind}" if owner else kind
        if logical_name.casefold() == wanted:
            matches.append((entry, path))
    if not matches:
        raise ErtError(f"Модуль {address} не найден в {md}")
    if len(matches) != 1:
        paths = ", ".join(path for _, path in matches)
        raise ErtError(f"Имя модуля {address} неоднозначно: {paths}")
    entry, path = matches[0]
    return _module_bytes(compound, entry, path).decode("cp1251")


def read_forms(compound, metadata):
    """The forms of a 1Cv7.MD in directory order: each dialog is named by the module of its folder."""
    paths = cfb_paths(compound)
    forms = []
    for entry in compound.directory_entries:
        if entry.object_type != 2 or entry.name != DIALOG_STREAM or entry.entry_id not in paths:
            continue
        path = paths[entry.entry_id]
        module_path = path[:-len(DIALOG_STREAM)] + MODULE_STREAM
        named = module_file(module_path, metadata)
        if named is None:
            raise ErtError(f"Диалог {path}: в папке описания, а не формы")
        file, owner, kind = named
        match = PATH.match(module_path)
        objects = (tuple(owner.split(".", 1)) if owner and match and match[1] == match[2]
                   and match[2] in OBJECT_FORMS else None)
        payload = compound.read_stream(entry)
        try:
            text = decode_dialog(payload)
        except (ErtError, ValueError, UnicodeDecodeError) as error:
            raise ErtError(f"Диалог {path} не читается: {error}") from None
        forms.append(Form(file[:-len(SUFFIX)] + FORM_SUFFIX, file, path, module_path, entry.entry_id, owner, kind,
                          objects, payload, text))
    return forms


def _open(data, path):
    """(compound, metadata, modules, forms) of a 1Cv7.MD."""
    metadata = Metadata(data, path)
    compound = CompoundFile(data)
    return compound, metadata, read_modules(compound, metadata), read_forms(compound, metadata)


def _describe(form, metadata):
    """(description, None) of a form, or (None, reason) when its dialog does not rebuild losslessly."""
    from .form77 import describe
    try:
        return describe(form.text, metadata), None
    except ErtError as error:
        return None, str(error)


def extract(md, output):
    """Every module of a 1Cv7.MD into a new directory, UTF-8, the description of every form next to
    its module, and the index modules.json."""
    from .form77 import dumps, loads
    md, data = _input(md)
    output = _destination(output)
    compound, metadata, modules, forms = _open(data, md)
    # A dialog a description would not rebuild losslessly gets none: its form stays the template's.
    found = [(form, *_describe(form, metadata)) for form in forms]
    descriptions = [(form, description) for form, description, _ in found if description is not None]
    undescribed = [{"file": form.file, "path": form.path, "reason": reason} for form, _, reason in found if reason]
    index = {"schema_version": INDEX_VERSION, "format": FORMAT, "md": metadata.public() | {"path": None},
             "modules": [module.public() for module in modules],
             "forms": [form.public() | {"described": reason is None} for form, _, reason in found]}
    staging = Path(tempfile.mkdtemp(dir=output.parent, prefix=".harness77-"))
    try:
        for module in modules:
            target = staging / module.file
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as stream:
                stream.write(module.raw.decode("cp1251").encode("utf-8"))
        for form, description in descriptions:
            with open(staging / form.file, "xb") as stream:
                stream.write(dumps(description).encode("utf-8"))
        with open(staging / INDEX, "x", encoding="utf-8", newline="\n") as stream:
            json.dump(index, stream, ensure_ascii=False, indent=1)
        for module in modules:
            if (staging / module.file).read_bytes().decode("utf-8").encode("cp1251") != module.raw:
                raise ErtError(f"Файл {module.file} после записи отличается от модуля")
        for form, description in descriptions:
            if loads((staging / form.file).read_bytes()) != description:
                raise ErtError(f"Описание {form.file} после записи отличается от формы")
        _unchanged([(md, data)])
        publish_with_retry(os.rename, staging, output)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        if staging.exists():
            raise ErtError(f"Не удалён временный каталог {staging}") from None
        raise
    return {"schema_version": 1, "tool": "harness77", "operation": "md-extract", "status": "passed",
            "scope": "md_module_extract", "input": {"path": str(md), **metadata.public()},
            "output": {"path": str(output), "modules": len(modules), "forms": len(descriptions), "encoding": "utf-8",
                       "index": INDEX, "index_sha256": sha256((output / INDEX).read_bytes())},
            "forms_not_described": undescribed, "picture_ids": sorted(gallery_picture_ids(compound)),
            "inputs_unchanged": True, "platform_checked": False}


def _indexed_streams(index, section):
    """Check the original hashes and stream locations recorded for a schema project."""
    rows = index[section]
    if not isinstance(rows, list):
        raise ValueError(f"{section}: ожидался массив")
    kind, hash_key = ("формы", "dialog_sha256") if section == "forms" else ("модуля", "sha256")
    recorded, paths = {}, set()
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"{section}[{i}]: ожидался объект")
        for key in ("file", hash_key, "path"):
            if key == "path" and section == "modules" and key not in row:
                continue  # An older extraction may have only the module's file and hash.
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError(f"{section}[{i}].{key}: ожидалась непустая строка")
        file = row["file"].casefold()
        if file in recorded:
            raise ValueError(f"повторяется файл {kind} {row['file']}")
        stream = row.get("path")
        if stream is not None:
            if stream.casefold() in paths:
                raise ValueError(f"повторяется путь потока {kind} {stream}")
            paths.add(stream.casefold())
        recorded[file] = (row[hash_key], stream)
    return recorded


def _index(folder, inputs, *, schema_project):
    """Module records, optional v2 dialog records, and the public extraction identity."""
    path = folder / INDEX
    if not path.is_file():
        return None, None, None
    raw = path.read_bytes()
    inputs.append((path, raw))
    try:
        index = json.loads(raw.decode("utf-8"), object_pairs_hook=schema77.unique_keys if schema_project else None)
        if schema_project and type(index.get("schema_version")) is not int:
            raise ValueError("версия индекса schema_version должна быть целым числом")
        if index.get("format") != FORMAT or index.get("schema_version") not in INDEX_VERSIONS:
            raise ValueError("не индекс md-extract")
        dialogs = None
        if schema_project:
            recorded = _indexed_streams(index, "modules")
            if index["schema_version"] == 2 and "forms" in index:
                dialogs = _indexed_streams(index, "forms")
        else:
            recorded = {row["file"].casefold(): (row["sha256"], None) for row in index["modules"]}
        md_sha256 = (index.get("md") or {}).get("sha256")
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise ErtError(f"{INDEX}: {error}") from None
    return recorded, dialogs, {"sha256": sha256(raw), "md_sha256": md_sha256}


def _check_dialog_index(form, recorded):
    file = form.file.casefold()
    if file not in recorded:
        raise ErtError(f"{INDEX}: формы {form.file} нет в индексе извлечения")
    before, stream = recorded[file]
    if stream.casefold() != form.path.casefold():
        raise ErtError(f"{INDEX}: для {form.file} указан путь диалога {stream!r}, в шаблоне — {form.path!r}")
    if before != form.public()["dialog_sha256"]:
        raise ErtError(f"{INDEX}: dialog_sha256 формы {form.file} не совпадает с диалогом шаблона")


def _files(folder):
    """Relative paths ("/") of the files of the module directory, sorted."""
    found = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        for name in sorted(files):
            found.append((Path(root) / name).relative_to(folder).as_posix())
    return found


def _changed(module, path, raw, recorded):
    """(new Windows-1251 text, encoding) of a module file, or None when its text is the template's."""
    try:
        text, encoding = _decode(raw, "auto")
    except UnicodeDecodeError as error:
        raise ErtError(f"{path}: не читается как UTF-8, UTF-16 с BOM или Windows-1251: {error}") from None
    text = normalize_newlines(text)
    if text == normalize_newlines(module.raw.decode("cp1251")):
        return None
    try:
        new = text.encode("cp1251")
    except UnicodeEncodeError as error:
        line = text.count("\n", 0, error.start) + 1
        column = error.start - (text.rfind("\n", 0, error.start) + 1) + 1
        raise ErtError(f"{path}, строка {line}:{column}: символ {text[error.start]!r} "
                       f"(U+{ord(text[error.start]):04X}) нельзя записать в модуль 1С 7.7 (нужна Windows-1251)") from None
    if recorded is not None:
        before, stream = recorded.get(module.file.casefold(), (None, None))
        if before is None:
            raise ErtError(f"{path}: модуля нет в {INDEX} — файл не из этого извлечения")
        if stream is not None and stream.casefold() != module.path.casefold():
            raise ErtError(f"{INDEX}: для {path} указан путь потока {stream!r}, в шаблоне — {module.path!r}")
        if before != sha256(module.raw):
            raise ErtError(f"{path}: модуль {module.path} изменился в шаблоне после извлечения; "
                           "извлеките модули заново и перенесите правку")
    return new, encoding


def _verify(original, data, expected, dialogs=None, schema=None):
    """The rebuilt 1Cv7.MD: the same directory, the expected modules and dialogs ({entry id: stream
    bytes}), every other stream as it was."""
    dialogs = dialogs or {}
    check = CompoundFile(data)
    if len(check.directory_entries) != len(original.directory_entries):
        raise ErtError("Изменился состав каталога 1Cv7.MD")
    for old, new in zip(original.directory_entries, check.directory_entries):
        # Sector locations and sizes are rebuilt; names, tree links, CLSIDs and times stay.
        end = 116 if old.object_type in (2, 5) else 128
        if old.raw[:end] != new.raw[:end]:
            raise ErtError(f"Изменилась запись каталога: {old.name}")
        if old.object_type != 2:
            continue
        content = check.read_stream(new)
        if old.entry_id in expected:
            if decompress_module(content) != expected[old.entry_id]:
                raise ErtError(f"Модуль {old.name} после обратного чтения отличается")
        elif schema and schema[0] is not None and old.name == STREAM:
            if content != schema[0]:
                raise ErtError("Поток метаданных не совпал с планом")
        elif old.entry_id in dialogs:
            if content != dialogs[old.entry_id]:
                raise ErtError(f"Диалог {old.name} после обратного чтения отличается")
        elif content != original.read_stream(old):
            raise ErtError(f"Изменился посторонний поток: {old.name}")
    metadata = Metadata(data)
    if schema:
        schema77.verify(metadata, schema[1])


def _global_module(text):
    from .lint77 import Source, parse
    return parse(Source("ГлобальныйМодуль", "ГлобальныйМодуль", text, is_global=True))


def exports(text):
    """Casefolded names of the exported procedures and functions of a global module's text."""
    return frozenset(schema77.exported_symbols(_global_module(text)))


def _form_change(form, relative, raw, metadata, module_text, global_exports, picture_ids, original_metadata):
    """The rebuilt form and its optional changed Dialog Stream."""
    from .form77 import FormContext, describe, dialog_payload, loads, rebuild
    try:
        description = loads(raw)
        if description == describe(form.text, metadata, description["schema_version"]):
            return None
        # Resolve kinds in the resulting MD, but protect only bindings that existed before the edit.
        # check_form_links binds the new catalog attribute to controls in the resulting card.
        result = rebuild(form.text, description, module_text, metadata, metadata,
                         FormContext.of(form.owner, original_metadata, global_exports(), form.module),
                         picture_ids=picture_ids)
        if result.text == form.text and result.module_text == module_text:
            return None
        if result.text == form.text:
            return result, None
        payload = dialog_payload(result.text, form.payload)
        if decode_dialog(payload) != result.text:
            raise ErtError("диалог не читается обратно")
    except ErtError as error:
        raise ErtError(f"{relative}: {error}") from None
    return result, payload


def build(template, modules, output, *, allow_schema=True):
    """A new 1Cv7.MD: the template with the modules and the form dialogs whose files differ from it."""
    template, data = _input(template)
    folder = Path(modules).resolve(strict=True)
    if not folder.is_dir():
        raise ErtError(f"Модули задаются каталогом (раскладка md-extract): {folder}")
    output = _destination(output) if output is not None else None
    compound, metadata, found, forms = _open(data, template)
    by_file = {module.file.casefold(): module for module in found}
    by_form = {form.file.casefold(): form for form in forms}
    inputs, changes, seen, described = [(template, data)], {}, {}, []
    schema = None
    metadata_changes = {}
    original_metadata = metadata
    project = folder / schema77.PROJECT
    schema_project = project.is_file()
    recorded, indexed_forms, index = _index(folder, inputs, schema_project=schema_project)
    if schema_project:
        if not allow_schema:
            raise ErtError("Обычный run не принимает schema77.json, в том числе для проектов без реорганизации")
        raw = project.read_bytes()
        inputs.append((project, raw))
        if index and index["md_sha256"] != metadata.sha256:
            raise ErtError("Индекс проекта изменения схемы получен из другого шаблона")
        schema = schema77.prepare(metadata, schema77.specification(raw, metadata))
        if "enumeration" in schema[1]:
            schema77.check_enum_links(forms, schema[1]["enumeration"])
        if schema[0] is not None:
            metadata_changes[compound.find_stream(STREAM).entry_id] = schema[0]
            metadata = Metadata(compound.rebuild(metadata_changes))
            schema77.verify(metadata, schema[1])
    for relative in _files(folder):
        if relative == INDEX or (schema and folder / relative == project):
            continue
        form = by_form.get(relative.casefold())
        module = by_file.get(relative.casefold())
        if module is None and form is None:
            what = "такой формы" if relative.casefold().endswith(FORM_SUFFIX) else "такого модуля"
            raise ErtError(f"{relative}: в {template.name} нет {what} (новые модули и формы не создаются; "
                           "имена файлов — как у md-extract)")
        file = module.file if module is not None else form.file
        if file in seen:
            raise ErtError(f"{relative} и {seen[file]}: один {'модуль' if module is not None else 'диалог'} {file}")
        seen[file] = relative
        raw = (folder / relative).read_bytes()
        inputs.append((folder / relative, raw))
        if form is not None:
            described.append((form, relative, raw))
            continue
        changed = _changed(module, relative, raw, recorded)
        if changed is not None:
            changes[module.file] = (module, *changed)
    # A formula and an identifier are checked against the modules as they will be in the build.
    final = {module.file: module.raw.decode("cp1251") for module in found}
    final.update({file: new.decode("cp1251") for file, (_, new, _) in changes.items()})
    global_file = "ГлобальныйМодуль" + SUFFIX

    @cache
    def global_module():
        # Browser also needs the declarations and diagnostics behind the export names.
        return _global_module(final.get(global_file, ""))

    @cache
    def global_exports():
        return frozenset(schema77.exported_symbols(global_module()))

    form_changes = []
    picture_ids = gallery_picture_ids(compound) if described else ()
    for form, relative, raw in described:
        source = final.get(form.module_file)
        changed = _form_change(form, relative, raw, metadata, source, global_exports, picture_ids, original_metadata)
        if changed is not None:
            result, payload = changed
            if result.module_text != source:
                module = by_file[form.module_file.casefold()]
                generated = _changed(module, module.file, result.module_text.encode("utf-8"), recorded)
                if generated is None:
                    # A form edit can regenerate exactly the template's module (e.g. form.tabs).
                    changes.pop(module.file, None)
                    final[module.file] = module.raw.decode("cp1251")
                    if payload is None:
                        continue
                else:
                    new, encoding = generated
                    if module.file in changes:
                        encoding = changes[module.file][2]
                    changes[module.file] = (module, new, encoding)
                    final[module.file] = new.decode("cp1251")
            form_changes.append((form, result, payload))
    if schema and "attribute" in schema[1]:
        attr = schema[1]["attribute"]
        schema77.check_form_links(compound, forms, attr, {form.entry_id: result for form, result, _ in form_changes})
        card = by_file.get(f"Справочник/{attr['catalog']}/ФормаЭлемента{SUFFIX}".casefold())
        if card is not None:
            schema77.check_attribute_module(final[card.file], attr)
    if schema and "browser" in schema[1]:
        from .form77 import Rebuilt, dialog_payload, kinds, module_names
        plan = schema[1]
        name = "Документ/" + plan["browser"]["document"] + "/Форма.json"
        targets = [form for form in forms if form.file.casefold() == name.casefold()]
        if len(targets) != 1 or not any(module.path == targets[0].module_path for module in found):
            raise ErtError(f"Нет формы или модуля {name} либо форма неоднозначна")
        form = targets[0]
        item = next((item for item in form_changes if item[0] is form), None)
        if item:
            form_changes.remove(item)
        current = item[1] if item else Rebuilt(form.text, [], "kept", [], final[form.module_file])
        tables = schema77.table_names(compound, form)
        # Only edited modules can remove a previously available routine from a retained formula.
        previous = set()
        if form.module_file in changes:
            original_module = by_file[form.module_file.casefold()]
            previous, _ = module_names(original_module.raw.decode("cp1251"))
        if global_file in changes:
            previous.update(exports(by_file[global_file.casefold()].raw.decode("cp1251")))
        updated = schema77.browser_change(current.text, final[form.module_file], metadata, plan, tables,
                                          global_module=global_module(), previous=previous, form_changes=current.changes)
        result = current._replace(text=updated, changes=[*current.changes, {"browser": plan["browser"]}],
                                  kinds=kinds(updated, metadata, metadata))
        form_changes.append((form, result, dialog_payload(updated, form.payload)))
    if indexed_forms is not None:
        for form, _, _ in form_changes:
            _check_dialog_index(form, indexed_forms)
    expected = {module.entry_id: new for module, new, _ in changes.values()}
    dialogs = {form.entry_id: payload for form, _, payload in form_changes if payload is not None}
    replacements = {key: compress_module(new) for key, new in expected.items()} | dialogs | metadata_changes
    rebuilt = compound.rebuild(replacements) if replacements else data
    verify = lambda disk: _verify(compound, disk, expected, dialogs, schema)
    verify(rebuilt)
    if output is None:
        _unchanged(inputs)
        result = {"sha256": sha256(rebuilt), "size_bytes": len(rebuilt), "published": False}
    else:
        result = _publish(output, rebuilt, verify, inputs)
    return {"schema_version": 1, "tool": "harness77", "operation": "md-build" if output else "md-plan",
            "status": "passed", "scope": "md_schema_build" if schema else "md_module_build",
            **({"plan": schema[1]} if schema else {}),
            "template": {"path": str(template), **original_metadata.public()},
            "modules": {"path": str(folder), "files": len(seen) - len(described), "forms": len(described),
                        "index": index},
            "output": result, "rebuilt": bool(replacements),
            "changed": [{"file": module.file, "path": module.path, "object": module.object, "module": module.module,
                         "encoding": encoding, "sha256_before": sha256(module.raw), "sha256_after": sha256(new),
                         "lines_before": module.raw.count(b"\n") + 1, "lines_after": new.count(b"\n") + 1}
                        for module, new, encoding in changes.values()],
            "unchanged_modules": len(found) - len(changes),
            "changed_forms": [{"file": form.file, "path": form.path, "object": form.object, "module": form.module,
                               "module_file": form.module_file, "module_path": form.module_path,
                               "dialog_sha256_before": sha256(form.text.encode("cp1251")),
                               "dialog_sha256_after": sha256(rebuilt_form.text.encode("cp1251")),
                               "changes": rebuilt_form.changes, "kinds": rebuilt_form.kinds}
                              for form, rebuilt_form, _ in form_changes],
            "unchanged_forms": len(forms) - len(form_changes),
            "verification": {"disk_readback": output is not None, "changed_modules": True, "changed_dialogs": True,
                             "other_streams": True, "directory_metadata": True, "metadata_stream": True,
                             "inputs_unchanged": True},
            "platform_checked": False}


# A compile error 1C 7.7 reports: "<source with <<?>>> : {<module>(<line>)}: <message>" (task 021: the
# copy's event log and the message window name Глобальный модуль, Документ.<Имя>.Модуль Документа,
# Документ.<Имя>.Форма.Модуль).
COMPILE_ERROR = re.compile(r"(?P<source>.*) : \{(?P<module>[^{}]+)\((?P<line>\d+)\)\}: (?P<message>.*)\Z", re.S)
CLASSES = ("Справочник", "Документ", "Журнал", "Отчет", "Обработка")


# How 1C names the module of a form in a compile error, (class, the words between the object and
# «Модуль») -> the form's module in the layout; "*" is the name of a list form. A processing's form
# (task 022, series 0); a catalog's element, group and list forms, a journal's form and a report's form
# (task 023, series 0: Справочник.Банки.Форма.Модуль, …Форма группы.Модуль, …ФормаСписка.Основная.Модуль,
# Журнал.Доверенности.Форма.ФормаСписка.Модуль, Отчет.КурсыВалют.Форма.Модуль).
PLATFORM_FORMS = {("Документ", ("Форма",)): "Форма", ("Обработка", ("Форма",)): "Форма",
                  ("Отчет", ("Форма",)): "Форма", ("Справочник", ("Форма",)): "ФормаЭлемента",
                  ("Справочник", ("Форма группы",)): "ФормаГруппы",
                  ("Справочник", ("ФормаСписка", "*")): "ФормаСписка.*", ("Журнал", ("Форма", "*")): "ФормаСписка.*"}


def platform_module(name):
    """The file in the layout of a module as 1C names it in a compile error, or None."""
    if name == "Глобальный модуль":
        return "ГлобальныйМодуль" + SUFFIX
    parts = name.split(".")
    if len(parts) == 3 and parts[0] == "Документ" and parts[2] == "Модуль Документа":
        return f"Документ/{parts[1]}/МодульДокумента{SUFFIX}"
    if len(parts) < 4 or parts[-1] != "Модуль":
        return None
    words = parts[2:-1]
    named = words[-1] if len(words) == 2 and IDENTIFIER.match(words[-1]) else None
    module = PLATFORM_FORMS.get((parts[0], tuple(words if named is None else (*words[:-1], "*"))))
    if module is None:
        return None
    return f"{parts[0]}/{parts[1]}/{module.replace('*', named or '*')}{SUFFIX}"


def configuration_diagnostics(entries, changed, texts=None):
    """Compile errors of configuration modules in a session's event log entries (basecopy77.session_log).

    changed: the rows of md-build's "changed"; texts: {file: built text} to place the error's column
    on the module's own line (1C shows the line without its indent). A module 1C names but the
    layout does not map (a form name not seen in tasks 022–023, say) counts as changed when its object's module was.
    """
    files = {row["file"] for row in changed}
    objects = {row["object"] for row in changed if row.get("object")}
    found = []
    for entry in entries:
        match = COMPILE_ERROR.match(entry.get("text", ""))
        if entry.get("event") != "GrbgSyntaxErr" or match is None:
            continue
        module = match["module"]
        file = platform_module(module)
        if file is None and not module.startswith(tuple(c + "." for c in CLASSES)):
            continue  # an external processing's own module: the ERT checks report it
        source, line = match["source"], int(match["line"])
        row = {"module": module, "file": file, "line": line, "message": match["message"], "time": entry.get("time")}
        if source.count("<<?>>") == 1:
            row["source_line"] = source.replace("<<?>>", "", 1).strip()
            lines = (texts or {}).get(file, "").splitlines()
            before = source.split("<<?>>", 1)[0].lstrip()
            if 0 < line <= len(lines) and before and lines[line - 1].find(before) >= 0:
                row["column"] = lines[line - 1].find(before) + len(before) + 1
        owner = ".".join(module.split(".")[:2])
        row["changed"] = file in files if file is not None else owner in objects
        found.append(row)
    return found


def main(command, argv):
    parser = argparse.ArgumentParser(prog=f"harness77 {command}", allow_abbrev=False)
    if command == "md-read":
        parser.add_argument("input", type=Path, help="1Cv7.MD")
        parser.add_argument("address", help="Например, Документ.ОказаниеУслуг.МодульДокумента")
        args = parser.parse_args(argv)
        try:
            text = read_module(args.input, args.address)
        except (OSError, ValueError, ErtError, struct.error, RuntimeError) as exc:
            print(f"md-read: {exc}", file=sys.stderr)
            return 2
        # Keep CRLF and the final line exactly as they are in the module.
        sys.stdout.buffer.write(text.encode("utf-8"))
        return 0
    if command in ("md-build", "md-plan"):
        parser.add_argument("--template", required=True, type=Path, help="1Cv7.MD-шаблон (база стенда)")
        parser.add_argument("--modules", required=True, type=Path,
                            help="Каталог модулей в раскладке md-extract; отсутствующие файлы — без изменений")
        if command == "md-build":
            parser.add_argument("--output", required=True, type=Path, help="Новый 1Cv7.MD в существующем каталоге")
        else:
            parser.set_defaults(output=None)
    else:
        parser.add_argument("input", type=Path, help="1Cv7.MD")
        parser.add_argument("--output", required=True, type=Path, help="Новый каталог в существующем")
    args = parser.parse_args(argv)
    try:
        report = build(args.template, args.modules, args.output) if command in ("md-build", "md-plan") \
            else extract(args.input, args.output)
        sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
        return 0
    except (OSError, ValueError, ErtError, struct.error, RuntimeError) as exc:
        report = {"schema_version": 1, "tool": "harness77", "operation": command, "status": "blocked",
                  "scope": "md_module_extract" if command == "md-extract" else "md_module_build",
                  "output_path": str(args.output) if args.output else None, "error": str(exc), "platform_checked": False}
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        return 2
