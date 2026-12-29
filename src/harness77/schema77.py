"""Plan an enumeration, a non-periodic catalog field and/or a computed document column.

The project is bound to the exact template. Only the documented subset of the
7.7 DBF layout used by ТиС is writable. The exchange stream uses version 10009
(as in GComp 2.2.15), never the old 10011 CRC on changed records. Only
Configurator may turn this transport file into an installed configuration.
"""
from collections import deque
from copy import deepcopy
from dataclasses import replace
from functools import cache
import json
import re

from . import form77 as form
from .catalog77 import load_packaged
from .ert_module import ErtError, decode_dialog, encode_dialog, parse_dialog
from .lint77 import (FORM_TABLE, KEYWORDS, Parsed, Source, cfb_paths, check_calls, is_unqualified_call,
                     load_builtins, load_catalog, module_variables, parse, scopes, split_arguments)
from .metadata77 import ATTRIBUTES, CLASSES, GENERAL, Metadata, NUMBER, TYPES, _section, type_name
from .moxcel77 import MOXEL_NAME, area_names, worksheets

PROJECT = "schema77.json"
LAYOUT = ("10011", "10009")
TABLE = "Table Fields"
OPERATIONS = {"enumeration", "attribute", "browser"}
BROWSER_FIELDS = "document name caption function after procedure preserve"


def require(condition, why):
    if not condition:
        raise ErtError(f"{PROJECT}: {why}")


def section(tree, name):
    result = _section(tree, name)
    require(result, f"нет раздела {name}")
    return result


def unique_keys(pairs):
    """JSON object hook shared by the schema and its extraction index."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"повторяется ключ {key}")
        result[key] = value
    return result


def _keys(obj, keys, reserved, optional=()):
    required = set(keys.split())
    require(isinstance(obj, dict), f"ожидается объект с полями {keys}")
    extra = set(obj).difference(required, optional)
    require(not extra, f"неизвестные поля: {', '.join(sorted(extra))}")
    require(required <= obj.keys(), f"ожидаются поля {keys}")
    for key, value in obj.items():
        if key in OPERATIONS or key in {"schema_version", "values"}:
            continue
        require(isinstance(value, str) and 0 < len(value) <= 100 and value == value.strip()
                and all(ord(c) >= 32 for c in value), f"неверная строка {key}")
        try:
            value.encode("cp1251")
        except UnicodeEncodeError:
            raise ErtError(f"{PROJECT}: поле {key} нельзя записать в Windows-1251") from None
        if key not in {"caption", "template_sha256"}:
            require(form.NAME.fullmatch(value) and value.casefold() not in reserved,
                    f"недопустимое имя {value}")


def _check_template(spec, metadata):
    require(type(spec["schema_version"]) is int and spec["schema_version"] == 1, "неизвестная версия проекта")
    require(spec["template_sha256"] == metadata.sha256, "SHA-256 шаблона отличается, повторное применение запрещено")
    require(OPERATIONS.intersection(spec), "нужна хотя бы одна операция enumeration, attribute или browser")


def specification(raw, metadata):
    try:
        spec = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError) as error:
        raise ErtError(f"{PROJECT}: неверный JSON в UTF-8: {error}") from None
    reserved = load_catalog().reserved | KEYWORDS
    _keys(spec, "schema_version template_sha256", reserved, OPERATIONS)
    _check_template(spec, metadata)
    if "enumeration" in spec:
        enum = spec["enumeration"]
        _keys(enum, "name caption values", reserved)
        values = enum["values"]
        require(isinstance(values, list) and 0 < len(values) <= 255, "нужны значения перечисления (1–255)")
        for value in values:
            _keys(value, "name caption", reserved)
        for key in ("name", "caption"):
            require(len({v[key].casefold() for v in values}) == len(values),
                    f"повтор значения перечисления ({key})")
    if "attribute" in spec:
        _keys(spec["attribute"], "catalog name caption enum", reserved)
    if "browser" in spec:
        _keys(spec["browser"], BROWSER_FIELDS, reserved)
    return spec


def identifiers(tree):
    """Refers rows reference an existing object. They are not new definitions."""
    result = set()

    def visit(item):
        if not isinstance(item, list) or not item or item[0] == "Refers":
            return
        if isinstance(item[0], str) and NUMBER.fullmatch(item[0]):
            number = int(item[0])
            require(number not in result, f"конфликт идентификатора {number}")
            result.add(number)
        for part in item:
            if isinstance(part, list):
                visit(part)

    visit(tree)
    return result


def stream_text(tree):
    return form.serialize_dialog(tree)[:-2] + "\r\n"


def _layout(metadata):
    tree = metadata._tree
    header = section(tree, "MainDataContDef")
    require(len(header) == 4 and header[2] in LAYOUT and header[3] == "7120" and
            isinstance(header[1], str) and NUMBER.fullmatch(header[1]) and len(header[1]) <= 10,
            "неподдерживаемый MainDataContDef")
    if header[2] == "10011":
        crc = section(tree, "CRC")
        require(tree[-1] is crc and len(crc) == 2 and isinstance(crc[1], str) and crc[1].isdigit()
                and len(crc[1]) <= 10 and int(crc[1]) < 2**32, "неверная запись CRC")
    else:
        require(_section(tree, "CRC") is None, "лишняя запись CRC в 10009")
    return int(header[1]), header[2]


def _typed_rows(metadata):
    """Original records carrying a type code and kind number in fields 4 and 7."""
    for key in (GENERAL, "Consts"):
        yield from (metadata._section(key) or [])[1:]
    for cls, parts in ATTRIBUTES.items():
        for owner in (metadata._section(CLASSES[cls]) or [])[1:]:
            for part in parts:
                yield from (_section(owner, part) or [])[1:]


def _add_enumeration(tree, metadata, enum, first):
    require(metadata.number("E", enum["name"]) is None, "перечисление уже существует")
    # A free definition number may still be the target of a dangling E reference.
    for row in _typed_rows(metadata):
        if isinstance(row, list) and len(row) > 4 and row[4] == "E":
            require(len(row) > 7 and isinstance(row[7], str) and row[7].isdecimal() and len(row[7]) <= 10,
                    f"неверная ссылка на перечисление у {row[1]}")
            require(int(row[7]) != first,
                    f"реквизит {row[1]} уже ссылается на номер нового перечисления {first}")
    values = [[str(first + i), v["name"], "", v["caption"], v["caption"]]
              for i, v in enumerate(enum["values"], 1)]
    section(tree, "EnumList").append([str(first), enum["name"], "", enum["caption"], ["EnumVal", *values]])
    return {"name": enum["name"], "id": first,
            "values": [{"id": int(v[0]), "name": v[1], "caption": v[4]} for v in values]}


@cache
def _form_attributes():
    # Only attributes common to all forms. Таблица/Table depends on the actual worksheets.
    return frozenset(name.casefold() for item in load_packaged()["items"]
                     if item["kind"] == "attribute" and item["folder"] == "Контекст формы/Атрибуты"
                     for name in (item["name_ru"], item["name_en"]) if name)


def _builtin_names(cls):
    # The catalog has English aliases and line attributes. The form also knows ВремяДок.
    return load_catalog().object_attributes[cls] | _form_attributes() | {name.casefold() for name in form.BUILTIN[cls]}


def _add_attribute(tree, metadata, attr, number, created):
    catalog = attr["catalog"]
    catalog_id = metadata.number("B", catalog)
    require(catalog_id, f"нет справочника {catalog}")
    metadata.catalog(catalog)  # Also check the catalog's own owner, if any.
    attrs = metadata.attributes("Справочник", catalog)
    require(attr["name"].casefold() not in attrs.keys() | _builtin_names("Справочник"),
            f"имя реквизита уже занято: {attr['name']}")
    record = next(r for r in section(tree, "SbCnts")[1:] if r[0] == str(catalog_id))
    params = section(record, "Params")
    require(all(isinstance(r, list) and len(r) == 17 for r in params[1:]), "неизвестный формат Params")

    name = attr["enum"]
    if created and created["name"].casefold() == name.casefold():
        type_id, kind, source = created["id"], created["name"], "enumeration"
    else:
        type_id = metadata.number("E", name)
        kind = metadata.names.get(("E", type_id))
        require(kind and kind.casefold() == name.casefold() and metadata.enum_values(kind) is not None,
                f"нет перечисления {name} для типа реквизита")
        source = "template"
    params.append([str(number), attr["name"], "", attr["caption"], "E", "0", "0", str(type_id),
                   "0", "0", "0", "1", "0", "0", "1", "0", "0"])
    return {"catalog": catalog, "catalog_id": catalog_id, "id": number, "name": attr["name"],
            "type": "Перечисление." + kind, "type_id": type_id, "type_source": source,
            "periodic": False, "use": "element", "backfill": False}


def table_names(compound, dialog):
    """Only worksheet names from lint77's form context. Controls can change in this build."""
    folder = dialog.path.rpartition("/")[0]
    entries = compound.directory_entries
    streams = {entries[i].name: entries[i] for i, path in cfb_paths(compound).items()
               if entries[i].object_type == 2 and path.rpartition("/")[0] == folder}

    def read(name):
        return compound.read_stream(streams[name]) if name in streams else b""

    pages = worksheets(read("Container.Contents"))
    titles = MOXEL_NAME.findall(read("Container.Profile").decode("cp1251", "replace"))
    require(len(titles) <= 1, f"{dialog.file}: повторяется MoxelName в Container.Profile")
    if not titles or titles[0] in ("", "\x01Blank"):
        return FORM_TABLE if pages else set()
    # Keep all matches. A title -> page dictionary would silently choose the last duplicate.
    title = titles[0].replace('""', '"')
    matches = [page for page, name in pages if name == title]
    require(len(matches) == 1, f"{dialog.file}: MoxelName {title!r}: ожидалась одна таблица, найдено {len(matches)}")
    page = matches[0]
    areas = area_names(read(page))
    require(areas is not None, f"{dialog.file}: не удалось прочитать контекст формы, таблица {page}")
    return FORM_TABLE | {area.casefold() for area in areas}


def _controls(dialog, text):
    # Unedited dialogs need not be serializable as a form project.
    controls = (_section(parse_dialog(text), "Controls") or [])[1:]
    for control in controls:
        require(isinstance(control, list) and len(control) > form.OBJECT
                and all(isinstance(v, str) for v in control[:form.OBJECT + 1]),
                f"{dialog.file}: неизвестная структура элемента формы")
    return controls


def _reference_number(control, where):
    # form._kind also returns None for malformed reference fields, just as for untyped fields.
    number = form._int(control[form.OBJECT], where)
    require((control[form.LENGTH], control[form.PRECISION]) == ("0", "0"),
            f"{where}: ссылка {control[form.TYPE]}/{number}: длина и точность должны быть нулевыми")
    return number


def check_enum_links(forms, enum):
    """Check the original dialogs before a new kind can resolve a dangling E reference."""
    for dialog in forms:
        if '"E"' not in dialog.text:
            continue
        for control in _controls(dialog, dialog.text):
            if control[form.TYPE] == "E":
                where = f"{dialog.file}: элемент {control[form.ID]}"
                require(_reference_number(control, where) != enum["id"],
                        f"{where} уже ссылается на новое перечисление {enum['id']}")


def check_form_links(compound, forms, attr, edits):
    """Bind the new attribute in the final card, including any ordinary form edits."""
    for dialog in forms:
        if (dialog.module not in form.CATALOG_FORMS or not dialog.owner
                or dialog.owner[1].casefold() != attr["catalog"].casefold()):
            continue
        element = form.CATALOG_FORMS[dialog.module] == attr["use"]
        if element:
            require(attr["name"].casefold() not in table_names(compound, dialog),
                    f"{dialog.file}: имя реквизита {attr['name']} занято в контексте таблицы формы")
        edit = edits.get(dialog.entry_id)
        final = _controls(dialog, edit.text if edit else dialog.text)
        for control in final:
            if control[form.IDENTIFIER].casefold() != attr["name"].casefold():
                continue
            where = f"{dialog.file}: элемент {control[form.ID]}"
            changes = [c for c in edit.changes if str(c["control"]) == control[form.ID]] if edit else []
            require(not any(c.get("property") == "identifier" for c in changes),
                    f"{where}: смена идентификатора меняет привязку поля к реквизиту {attr['name']}")
            require(element and control[form.CLASS] in form.DATA_CLASSES
                    and form._kind(control) == ("E", attr["type_id"]),
                    f"{where} несовместим с реквизитом {attr['name']} типа {attr['type']}")
            for change in changes:
                if "added" in change:
                    change["attribute"] = f"{dialog.object}.{attr['name']}"


def _browser_links(metadata, col, rows=()):
    document = col["document"]
    document_id = metadata.number("O", document)
    require(document_id, f"нет документа {document}")
    fields = metadata.attributes("Документ", document)
    owner_names = fields.keys() | _builtin_names("Документ")
    require(col["name"].casefold() not in owner_names,
            f"вычисляемая колонка перекроет реквизит или атрибут формы: {col['name']}")
    for key in ("function", "procedure"):
        require(col[key].casefold() not in owner_names,
                f"имя обработчика {col[key]} занято в контексте документа {document}")
    require(col["after"].casefold() != col["preserve"].casefold(), "совпадают изменяемая и защищённая колонки")
    doc = next(r for r in metadata._section("Documents")[1:] if r[0] == str(document_id))
    numbers = {row[1].casefold(): int(row[0]) for row in section(doc, TABLE)[1:]}

    def field_id(name):
        field = fields.get(name.casefold())
        require(field and field.part == TABLE, f"нет реквизита табличной части {document}.{name}")
        if field.code in TYPES:
            require(type_name(field.code, field.number, metadata) is not None,
                    f"неверный тип поля {document}.{field.name}: {field.code}/{field.number}")
        return numbers[name.casefold()]

    # Field 8 is the table attribute number for bound columns, zero for computed columns.
    for row in rows:
        if row[8] != "0":
            require(row[8] == str(field_id(row[7])), f"нет привязки колонки {row[7]} к реквизиту {row[8]}")
    return {"document_id": document_id, "after_field_id": field_id(col["after"]),
            "preserve_field_id": field_id(col["preserve"])}


def _check_browser_links(metadata, col, rows=()):
    links = _browser_links(metadata, col, rows)
    require(all(col[key] == value for key, value in links.items()), "изменились привязки документа")


def prepare(metadata, spec):
    """Return the replacement metadata stream (None for a form alone) and the resolved plan."""
    _check_template(spec, metadata)
    first, version = _layout(metadata)
    # attributes() indexes every owner record, including registers. Check their shape first.
    metadata.objects()
    old = identifiers(metadata._tree)
    enum_size = len(spec["enumeration"]["values"]) + 1 if "enumeration" in spec else 0
    end = first + enum_size + int("attribute" in spec)
    require(first > max(old, default=0) and end < 2**31, "занят или неверен следующий идентификатор")
    plan = {"template_sha256": metadata.sha256, "source_format": version, "transport_format": version,
            "requires_reorganization": end != first}
    payload = None
    if end != first:
        require(decode_dialog(metadata.stream) == stream_text(metadata._tree),
                "неподдерживаемая разметка потока метаданных")
        tree = deepcopy(metadata._tree)
        if version == "10011":
            tree.pop()  # _layout checked that the old CRC is the final record.
        header = section(tree, "MainDataContDef")
        header[1], header[2] = str(end), "10009"
        plan["transport_format"] = header[2]
        if "enumeration" in spec:
            plan["enumeration"] = _add_enumeration(tree, metadata, spec["enumeration"], first)
        if "attribute" in spec:
            plan["attribute"] = _add_attribute(tree, metadata, spec["attribute"], first + enum_size,
                                               plan.get("enumeration"))
        require(identifiers(tree) == old | set(range(first, end)), "набор идентификаторов не совпал")
        payload = encode_dialog(stream_text(tree))
    if "browser" in spec:
        col = spec["browser"]
        plan["browser"] = {key: col[key] for key in BROWSER_FIELDS.split()} | _browser_links(metadata, col)
    return payload, plan


def verify(metadata: Metadata, plan):
    """Resolve the plan again in the result, including references to pre-existing types."""
    metadata.objects()
    identifiers(metadata._tree)
    if "enumeration" in plan:
        kind = plan["enumeration"]
        require(metadata.number("E", kind["name"]) == kind["id"], "неверный номер перечисления")
        require(metadata.enum_values(kind["name"]) == {v["name"].casefold(): v["name"] for v in kind["values"]},
                "неверный состав перечисления")
        enum = next(r for r in metadata._section("EnumList")[1:] if r[0] == str(kind["id"]))
        values = section(enum, "EnumVal")[1:]
        require([r[:2] for r in values] == [[str(v["id"]), v["name"]] for v in kind["values"]],
                "изменились номера или порядок значений перечисления")
    if "attribute" in plan:
        item = plan["attribute"]
        require(metadata.number("B", item["catalog"]) == item["catalog_id"], "изменился идентификатор справочника")
        created = plan.get("enumeration")
        source = "enumeration" if created and created["id"] == item["type_id"] else "template"
        require(item["type_source"] == source, "неверный источник типа реквизита")
        field = metadata.attributes("Справочник", item["catalog"]).get(item["name"].casefold())
        require(field and field.code == "E" and field.kind and "Перечисление." + field.kind == item["type"]
                and metadata.number("E", field.kind) == field.number == item["type_id"]
                and metadata.enum_values(field.kind) is not None
                and field.use == ("element",), "реквизит элемента или его тип не прочитан обратно")
        catalog = metadata._catalog_record(item["catalog"])
        attr = next(r for r in section(catalog, "Params")[1:] if r[1] == field.name)
        require(attr[0] == str(item["id"]) and attr[8:] == ["0", "0", "0", "1", "0", "0", "1", "0", "0"],
                "изменился номер или свойства реквизита")
    if "browser" in plan:
        _check_browser_links(metadata, plan["browser"])


def _default_value(tokens):
    """A literal default in a handler declaration, including a signed number."""
    if len(tokens) == 1 and tokens[0].kind in ("string", "date"):
        return True
    if len(tokens) == 2 and tokens[0].text in ("+", "-"):
        tokens = tokens[1:]
    return (len(tokens) == 1 and tokens[0].kind == "number"
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", tokens[0].text) is not None)


def _check_parameters(parsed, start, symbol, reserved, where):
    """Validate both sides of each default, including in a forward declaration."""
    opening = start + 2
    names = set()
    for part in split_arguments(parsed.tokens, opening + 1, parsed.pairs[opening]):
        if part and part[0].key in ("знач", "val"):
            part = part[1:]
        # Other calls in the dialog can supply mandatory arguments. An '=' always needs a literal.
        valid_tail = len(part) == 1 or (len(part) >= 3 and part[1].text == "=" and _default_value(part[2:]))
        require(valid_tail and part[0].kind == "id" and form.NAME.fullmatch(part[0].text)
                and part[0].key not in reserved and part[0].key not in names,
                f"{where}, строка {symbol.token.line}: неверный параметр обработчика {symbol.name}")
        names.add(part[0].key)


def _module_variables(parsed):
    """Read Перем between implementations too. Tab events can precede the original declarations."""
    tokens = []
    first = 0
    for start, end, symbol in scopes(parsed):
        if symbol:
            tokens.extend(parsed.tokens[i] for i in range(first, start) if i not in parsed.header_tokens)
            first = end + 1  # Skip the body and КонецПроцедуры / КонецФункции.
    tokens.extend(parsed.tokens[i] for i in range(first, len(parsed.tokens)) if i not in parsed.header_tokens)
    return module_variables(Parsed(parsed.source, tokens, []))


def check_attribute_module(module_text, attr):
    parsed = parse(Source("ФормаЭлемента", "ФормаЭлемента", module_text))
    require(attr["name"].casefold() not in parsed.symbols.keys() | _module_variables(parsed).keys(),
            f"имя реквизита {attr['name']} занято в модуле формы элемента справочника {attr['catalog']}")


def _check_handlers(module_text, spec, columns):
    parsed = parse(Source("Форма", "Форма", module_text))
    for error in parsed.diagnostics:
        if error.rule in ("L7701", "L7702", "L7703"):
            raise ErtError(f"{PROJECT}: ошибка модуля обработчика в строке {error.line} "
                           f"({error.rule}): {error.message}")
    variables = _module_variables(parsed)
    for identifier, (name, key) in columns.items():
        require(identifier not in parsed.symbols,
                f"имя колонки {name} ({key}) занято подпрограммой модуля формы")
        require(identifier not in variables,
                f"имя колонки {name} ({key}) занято переменной модуля формы")
    for key in ("function", "procedure"):
        name = spec[key].casefold()
        require(name not in variables, f"имя обработчика {spec[key]} занято переменной модуля формы")
        symbol = parsed.symbols.get(name)
        require(symbol and not symbol.forward and symbol.kind == key and all(symbol.optional),
                f"нет обработчика без обязательных аргументов {spec[key]} ({key})")
    return parsed, variables


def exported_symbols(parsed):
    return {key: symbol for key, symbol in parsed.symbols.items() if symbol.exported and not symbol.forward}


# Extra spellings in lint77-builtins.json with a known global signature. The dictionary
# also contains unpaired entries, so adjacent names are not necessarily synonyms.
GLOBAL_ALIASES = {
    "warning": "предупреждение",
    "question": "вопрос",
    "currentdate": "текущаядата",
    "workdate": "рабочаядата",
    "begofquarter": "начквартала",
    "endofquarter": "конквартала",
    "errordescription": "описаниеошибки",
    "inputnumber": "ввестичисло",
    "accperiodstart": "началопериодаби",
    "accperiodend": "конецпериодаби",
    "gettaposition": "получитьдатута",
    "systemtitle": "заголовоксистемы",
    "stroccurrencecount": "стрчисловхождений",
    # The raw catalog uses Cyrillic с here. lint77-signatures corrects it to Latin c.
    "committransa\u0441tion": "зафиксироватьтранзакцию",
}


@cache
def _platform_functions():
    # check_calls must recognize the spellings validated by _check_global_alias.
    # The full lint dictionary also includes methods that require a receiver.
    return frozenset(form.platform_functions()).union(GLOBAL_ALIASES)


def _check_global_alias(parsed, index):
    """Apply lint77's built-in rules after resolving declarations under the actual spelling."""
    token = parsed.tokens[index]
    name = GLOBAL_ALIASES[token.key]
    catalog = load_catalog()
    signature = catalog.builtin_signatures[name]
    close = parsed.pairs.get(index + 1)
    if close is None:
        return
    args = split_arguments(parsed.tokens, index + 2, close)
    if not signature.accepts(len(args)):
        parsed.report(token, "L7721", f"{token.text}: передано аргументов {len(args)}, "
                      f"допустимо {signature.expectation()}.")
    elif name in catalog.reserved and not all(args):
        parsed.report(token, "L7721", f"{token.text}: в пустой позиции аргумента требуется выражение.")
    if signature.procedure and index not in parsed.standalone_calls:
        parsed.report(token, "L7722", f"Процедура {token.text} вызывается как функция.")


@cache
def _module_builtins(*, is_global):
    """Bare calls and their context method limits. Global signatures are checked separately."""
    # Keep extra spellings such as CurrentDate. For names in the catalog use its scope,
    # even if the unscoped lint dictionary also lists them (e.g. ТекущийЭлемент).
    document_aliases = {"linecount": "количествострок", "isposted": "проведен", "post": "провести"}
    aliases = load_builtins() - load_catalog().calls
    limits: dict[str, int | None] = dict.fromkeys(_platform_functions() | (aliases - document_aliases.keys()))
    if is_global:
        return limits

    # Only the current document and its form have an implicit receiver. Other classes
    # may allow more arguments for the same name, e.g. КоличествоСтрок.
    folders = {"Контекст формы/Модуль формы/Методы", "Документ/Модуль формы/Методы",
               "Документ/Методы", "Документ/Метод подбора"}
    for item in load_packaged()["items"]:
        if item["kind"] != "method" or item["folder"] not in folders:
            continue
        for name in (item["name_ru"], item["name_en"]):
            if name:
                key = name.casefold()
                old, limit = limits.get(key, 0), item["max_params"]
                # An unknown or variadic overload has no proven upper bound.
                limits[key] = None if old is None or limit is None else max(old, limit)
    for alias, method in document_aliases.items():
        if alias in aliases and method in limits:
            limits[alias] = limits[method]
    return limits


def _module_references(parsed, roots, *, exports=(), context=()):
    """Follow unqualified calls once per routine, keeping the first caller for diagnostics."""
    bodies = {symbol.token.key: (start, end, symbol.name)
              for start, end, symbol in scopes(parsed) if symbol}
    local, shared = {}, {}
    pending = deque(roots.items())
    while pending:
        key, where = pending.popleft()
        if key in local or key in shared:
            continue
        if key not in parsed.symbols and key not in exports:
            continue  # Built-ins and unresolved names are handled by check_calls.
        require(key not in context, f"{where}: имя обработчика занято в контексте формы")
        if key not in parsed.symbols:
            shared[key] = where
            continue
        local[key] = where
        if key in bodies:
            start, end, caller = bodies[key]
            for i in range(start, end):
                if is_unqualified_call(parsed, i):
                    token = parsed.tokens[i]
                    pending.append((token.key, f"{caller}, строка {token.line}, вызов {token.text}"))
    return local, shared


def _module_call_errors(parsed, exports):
    """Use the same visible implementations for user calls, global aliases and context methods."""
    # Keep call diagnostics separate from the cached global module's parse result.
    calls = replace(parsed, diagnostics=[])
    limits = _module_builtins(is_global=parsed.source.is_global)
    check_calls(calls, exports, limits.keys(), strict=True)

    # An export on a forward declaration alone does not expose a private implementation.
    visible = parsed.symbols.keys() | exports.keys()
    for i, token in enumerate(parsed.tokens):
        if token.key in visible or not is_unqualified_call(parsed, i):
            continue
        if token.key in GLOBAL_ALIASES:
            _check_global_alias(calls, i)
            continue
        limit = limits.get(token.key)
        if limit is None:
            continue
        close = parsed.pairs.get(i + 1)
        if close is not None:
            count = len(split_arguments(parsed.tokens, i + 2, close))
            if count > limit:
                calls.report(token, "L7709", f"{token.text}: передано {count}, у метода не больше {limit}.")
    return calls.diagnostics


def _check_module_handlers(parsed, references, variables, *, exports, selected=()):
    """Check declarations and calls inside routines used by the dialog."""
    if not references:
        return
    module = "глобальный модуль" if parsed.source.is_global else "модуль формы"
    reserved = load_catalog().reserved | KEYWORDS
    call_errors = _module_call_errors(parsed, exports)
    errors = [d for d in parsed.diagnostics if d.severity == "error"] + call_errors
    ends = {body: end for body, end, symbol in scopes(parsed) if symbol} if errors else {}
    for start, (body, symbol) in parsed.declarations.items():
        key = symbol.token.key
        if key not in references:
            continue
        where = f"{references[key]}, {module}"
        if errors:
            # A diagnostic may fall between tokens (e.g. the missing semicolon in L7719).
            end = body if symbol.forward else ends[body]
            first, last = parsed.tokens[start], parsed.tokens[end - 1]
            for error in errors:
                if (first.line, first.column) <= (error.line, error.column) <= (last.line, last.column):
                    raise ErtError(f"{PROJECT}: {where}, ошибка обработчика в строке {error.line} "
                                   f"({error.rule}): {error.message}")
        require(key not in variables, f"{where}: имя обработчика {symbol.name} занято переменной")
        require(key not in selected or all(symbol.optional),
                f"{where}: обязательный параметр обработчика {symbol.name}")
        _check_parameters(parsed, start, symbol, reserved, where)

    # A changed signature must also work for callers outside the dialog's handlers.
    if selected and call_errors:
        sites = {(t.line, t.column) for t in parsed.tokens if t.key in selected}
        for error in call_errors:
            if (error.line, error.column) in sites:
                raise ErtError(f"{PROJECT}: {module}, строка {error.line} ({error.rule}): {error.message}")


def _check_formula_calls(parsed, handlers, *, previous, strict):
    """New formulas must resolve even nested calls. Retained ones may have unknown names."""
    signatures = load_catalog().builtin_signatures
    sites = set()
    for i, token in enumerate(parsed.tokens):
        if not is_unqualified_call(parsed, i):
            continue
        # check_calls prefers visible declarations and falls back to the built-in signature.
        if token.key in GLOBAL_ALIASES and token.key not in handlers:
            _check_global_alias(parsed, i)
        if strict or token.key in handlers or token.key in signatures or token.key in GLOBAL_ALIASES:
            sites.add((token.line, token.column))
        elif token.key in previous:
            raise ErtError(f"{PROJECT}: {parsed.source.module}: для вызова {token.text} больше нет объявления "
                           "в модуле формы или экспорта глобального модуля")
    if not sites:
        return
    check_calls(parsed, handlers, _platform_functions(), strict=strict)
    for error in parsed.diagnostics:
        if error.rule in ("L7704", "L7705", "L7706", "L7721", "L7722") and (error.line, error.column) in sites:
            raise ErtError(f"{PROJECT}: {parsed.source.module}, строка {error.line} "
                           f"({error.rule}): {error.message}")


def _check_formulas(formulas, module_text, global_module, previous, spec, columns, context):
    """Resolve names once per dialog, then check every call against its visible signature."""
    local, variables = _check_handlers(module_text, spec, columns)
    selected = {spec["function"].casefold(), spec["procedure"].casefold()}
    references = {}
    for parsed, _ in formulas:
        for i, token in enumerate(parsed.tokens):
            if is_unqualified_call(parsed, i):
                references.setdefault(token.key, f"{parsed.source.module}, вызов {token.text}")
    # Consider all export declarations, even if a conflicting private definition came last.
    declared_exports = {s.token.key for _, s in global_module.declarations.values() if s.exported}
    local_refs, shared = _module_references(local, references, exports=declared_exports, context=context)
    if shared:
        # Only the entry points from the form see its variables. Private helpers use global scope.
        global_refs, _ = _module_references(global_module, shared)
        conflicts = _module_variables(global_module).keys() | (variables.keys() & shared.keys())
        _check_module_handlers(global_module, global_refs, conflicts, exports={})
    exports = exported_symbols(global_module)
    _check_module_handlers(local, local_refs, variables, exports=exports, selected=selected)
    handlers = exports | local.symbols
    for parsed, strict in formulas:
        _check_formula_calls(parsed, handlers, previous=previous, strict=strict)


def _formula(text, location):
    """Check syntax before resolving calls, including calls without a closing parenthesis."""
    parsed = parse(Source("Browser", location, text))
    for error in parsed.diagnostics:
        # Built-in button actions such as #Закрыть give a directive warning.
        if error.severity == "error":
            raise ErtError(f"{PROJECT}: ошибка формулы Browser, {location}, строка {error.line} "
                           f"({error.rule}): {error.message}")
    require(not parsed.declarations, f"объявление подпрограммы в формуле Browser, {location}")
    return parsed


def _append_call(parsed, procedure):
    """Append to the code, keeping trailing comments outside the new call."""
    require(not parsed.diagnostics, "не удалось разобрать исходную формулу Browser")
    before = parsed.source.text
    tokens = parsed.tokens
    call = procedure + "()"
    for i, token in enumerate(tokens):
        if token.key == procedure.casefold() and is_unqualified_call(parsed, i) and parsed.pairs.get(i + 1) == i + 2:
            raise ErtError(f"{PROJECT}: вызов {call} уже присутствует")
    if not tokens:
        return call + (" " if before.startswith("//") else "") + before
    last = tokens[-1]
    # The lexer normalizes CRLF to LF. Locate the last token's end in the original text.
    lines = [0, *(m.end() for m in re.finditer(r"\r\n?|\n", before))]
    parts = last.text.split("\n")
    line = last.line - 1 + len(parts) - 1
    column = last.column - 1 if len(parts) == 1 else 0
    end = lines[line] + column + len(parts[-1])
    return before[:end] + ("" if last.text == ";" else ";") + call + before[end:]


def _computed(row):
    return row[3] == "STATIC" and row[8] == "0"


def _column_formula(row, generated=None):
    parsed = _formula(row[6], row[7])
    if generated:
        # The generated call must survive tokenization as a separate, argument-free call.
        i = len(parsed.tokens) - 3
        require(not parsed.diagnostics and i in parsed.standalone_calls and is_unqualified_call(parsed, i)
                and parsed.tokens[i].key == generated.casefold() and parsed.pairs.get(i + 1) == i + 2,
                f"ошибка формулы Browser: ожидался вызов {generated}()")
    if _computed(row):
        # STATIC evaluates an expression. Even a bare call must produce a value.
        parsed.standalone_calls.clear()
    return parsed


def _browser_columns(spec, by_name, control_names, table_context):
    """Resolve the two bindings and check the same column names the final module will see."""
    columns = {identifier: (row[7], row[3]) for identifier, row in by_name.items()}
    for key in ("after", "preserve"):
        identifier = spec[key].casefold()
        row = by_name.get(identifier)
        require(row and row[8] == str(spec[key + "_field_id"]), f"нет привязки колонки {spec[key]}")
        require(not any(other is not row and other[1].strip().casefold() == identifier for other in by_name.values()),
                f"неоднозначна колонка {spec[key]}")
        columns[identifier] = (spec[key], key)

    # The full handler context includes the columns themselves. Compare only with other form names.
    for identifier, (name, role) in columns.items():
        require(identifier not in control_names, f"имя колонки {name} ({role}) занято элементом формы")
        require(identifier not in table_context, f"имя колонки {name} ({role}) занято в контексте таблицы формы")
    new = spec["name"].casefold()
    require(new not in control_names, "имя колонки занято элементом формы")
    require(new not in table_context, f"имя колонки {spec['name']} занято в контексте формы")
    columns[new] = (spec["name"], "name")
    return columns


def browser_change(text, module_text, metadata, plan, table_context, *, global_module, previous, form_changes):
    spec = plan["browser"]
    tree, _, controls = form._structure(text)
    # A standalone Browser edit bypasses form.rebuild. Resolve references in the final dialog too.
    for control in controls[1:]:
        code = control[form.TYPE]
        if code in TYPES:
            where = f"Элемент {control[form.ID]}"
            number = _reference_number(control, where)
            require(type_name(code, number, metadata) is not None,
                    f"{where}: неверная ссылка {code}/{number} в форме документа {spec['document']}")
    browser = section(tree, "Browser")
    fixed = section(browser, "Fixed")
    require(len(browser) == 5 and len(form._browser(tree)) == 1 and browser[2] == "1" and
            isinstance(browser[1], str) and browser[1].isdigit() and int(browser[1]) < len(controls),
            "неподдерживаемая структура Browser")
    rows = fixed[1:]
    require(rows and all(isinstance(row, list) and len(row) == 22 and all(isinstance(x, str) for x in row)
                         and NUMBER.fullmatch(row[4]) and len(row[4]) <= 5 and row[7] for row in rows),
            "неизвестный формат Fixed")
    by_name = {row[7].casefold(): row for row in rows}
    ids = {int(row[4]) for row in rows}
    require(len(ids) == len(rows) == len(by_name), "повтор номера или имени колонки")
    # A column may be selected by either identifier or caption. Both can name the same row.
    labels = by_name.keys() | {row[1].strip().casefold() for row in rows}
    for key in ("name", "caption"):
        require(spec[key].casefold() not in labels, f"колонка уже существует: {spec[key]}")
    control_names = {r[form.IDENTIFIER].casefold() for r in controls[1:]}
    columns = _browser_columns(spec, by_name, control_names, table_context)
    context = control_names | by_name.keys() | table_context
    for key in ("function", "procedure"):
        require(spec[key].casefold() not in context, f"имя обработчика {spec[key]} занято в контексте формы")
    _check_browser_links(metadata, spec, rows)

    anchor = by_name[spec["after"].casefold()]
    before = anchor[6]
    anchor[6] = _append_call(_formula(before, anchor[7]), spec["procedure"])
    # Field 4 is local to Browser.Fixed. Field 8 is zero for a computed STATIC.
    next_id = max(ids) + 1
    require(next_id <= 65535, "нет свободного номера колонки")
    row = ["4", spec["caption"], "72", "STATIC", str(next_id), "", spec["function"] + "()", spec["name"],
           "0", "2", "80", "0", "0", "0", "2", "", "1", "268451840", "", spec["caption"], "", "0"]
    formulas = [(_column_formula(anchor, spec["procedure"]), False),
                (_column_formula(row, spec["function"]), True)]
    formulas.extend((_column_formula(other), False) for other in rows if other is not anchor and other[6])
    # Keep the exception for unknown template calls local to unchanged formulas.
    edited = {str(c["control"]) for c in form_changes if "added" in c or c.get("property") == "formula"}
    for control in controls[1:]:
        if control[form.FORMULA]:
            number = control[form.ID]
            formulas.append((_formula(control[form.FORMULA], f"элемент {number}"), number in edited))
    context.add(spec["name"].casefold())
    context.update(metadata.attributes("Документ", spec["document"]), _builtin_names("Документ"))
    _check_formulas(formulas, module_text, global_module, previous, spec, columns, context)
    fixed.insert(fixed.index(anchor) + 1, row)
    result = form.serialize_dialog(tree)
    require(form._structure(result)[0] == tree, "ошибка обратного чтения Browser")
    spec.update(id=next_id, type="computed string", formula=row[6], formula_before=before, formula_after=anchor[6])
    return result
