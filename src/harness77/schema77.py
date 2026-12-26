"""Add one enumeration, a non-periodic catalog field and a computed document column.

The project is bound to the exact template. Only the documented subset of the
7.7 DBF layout used by ТиС is writable. The exchange stream uses version 10009
(as in GComp 2.2.15), never the old 10011 CRC on changed records. Only
Configurator may turn this transport file into an installed configuration.
"""
from copy import deepcopy
import json

from . import form77 as form
from .ert_module import ErtError, decode_dialog, encode_dialog
from .metadata77 import Metadata, NUMBER, _section

PROJECT = "schema77.json"
LAYOUT = ("10011", "10009")
TABLE = "Table Fields"


def require(condition, why):
    if not condition:
        raise ErtError(f"{PROJECT}: {why}")


def section(tree, name):
    result = _section(tree, name)
    require(result, f"нет раздела {name}")
    return result


def _unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"повторяется ключ {key}")
        result[key] = value
    return result


def _keys(obj, keys):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), f"ожидаются поля {keys}")
    for key, value in obj.items():
        if key in {"schema_version", "enumeration", "attribute", "browser", "values"}:
            continue
        require(isinstance(value, str) and 0 < len(value) <= 100 and value == value.strip()
                and all(ord(c) >= 32 for c in value), f"неверная строка {key}")
        value.encode("cp1251")
        if key not in {"caption", "template_sha256"}:
            require(form.NAME.fullmatch(value) and value.casefold() not in form._reserved(),
                    f"недопустимое имя {value}")


def specification(raw, metadata):
    spec = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    _keys(spec, "schema_version template_sha256 enumeration attribute browser")
    require(type(spec["schema_version"]) is int and spec["schema_version"] == 1, "неизвестная версия проекта")
    require(spec["template_sha256"] == metadata.sha256, "SHA-256 шаблона отличается, повторное применение запрещено")
    enum, attr, browser = spec["enumeration"], spec["attribute"], spec["browser"]
    _keys(enum, "name caption values")
    _keys(attr, "catalog name caption enum")
    _keys(browser, "document name caption function after procedure preserve")
    require(attr["enum"] == enum["name"], "тип реквизита не ссылается на новое перечисление")
    values = enum["values"]
    require(isinstance(values, list) and 0 < len(values) <= 255, "нужны значения перечисления")
    for value in values:
        _keys(value, "name caption")
    for key in ("name", "caption"):
        require(len({v[key].casefold() for v in values}) == len(values), f"повтор значения перечисления ({key})")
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


def prepare(metadata, spec):
    """Construct the transport tree separately from the template used for dialog hashes."""
    enum, attr, col = spec["enumeration"], spec["attribute"], spec["browser"]
    tree = deepcopy(metadata._tree)
    header = section(tree, "MainDataContDef")
    require(len(header) == 4 and header[2] in LAYOUT and header[3] == "7120" and
            isinstance(header[1], str) and NUMBER.fullmatch(header[1]), "неподдерживаемый MainDataContDef")
    require(decode_dialog(metadata.stream) == stream_text(tree), "неподдерживаемая разметка потока метаданных")
    version = header[2]
    if version == "10011":
        crc = section(tree, "CRC")
        require(tree[-1] is crc and len(crc) == 2 and isinstance(crc[1], str) and crc[1].isdigit()
                and int(crc[1]) < 2**32, "неверная запись CRC")
        tree.pop()
        header[2] = "10009"
    else:
        require(_section(tree, "CRC") is None, "лишняя запись CRC в 10009")
    old = identifiers(tree)
    first = int(header[1])
    end = first + len(enum["values"]) + 2
    require(first > max(old, default=0) and end < 2**31, "занят или неверен следующий идентификатор")
    require(enum["name"].casefold() not in metadata.objects()["Перечисление"], "перечисление уже существует")
    catalog = attr["catalog"]
    attrs = metadata.attributes("Справочник", catalog)
    require(attrs is not None and metadata.number("B", catalog), f"нет справочника {catalog}")
    require(attr["name"].casefold() not in attrs and attr["name"].casefold() not in
            {n.casefold() for n in form.BUILTIN["Справочник"]}, "имя реквизита уже занято")
    catalogs = section(tree, "SbCnts")
    record = next(r for r in catalogs[1:] if r[1].casefold() == catalog.casefold())
    params = section(record, "Params")
    require(all(isinstance(r, list) and len(r) == 17 for r in params[1:]), "неизвестный формат Params")
    values = [[str(first + i), v["name"], "", v["caption"], v["caption"]]
              for i, v in enumerate(enum["values"], 1)]
    section(tree, "EnumList").append([str(first), enum["name"], "", enum["caption"], ["EnumVal", *values]])
    params.append([str(end - 1), attr["name"], "", attr["caption"], "E", "0", "0", str(first),
                   "0", "0", "0", "1", "0", "0", "1", "0", "0"])
    header[1] = str(end)
    require(identifiers(tree) == old | set(range(first, end)), "набор идентификаторов не совпал")
    document = col["document"]
    fields = metadata.attributes("Документ", document) or {}
    for key in ("after", "preserve"):
        field = fields.get(col[key].casefold())
        require(field and field.part == TABLE, f"нет реквизита табличной части {document}.{col[key]}")
    require(col["name"].casefold() not in fields, "вычисляемая колонка перекроет реквизит")
    payload = encode_dialog(stream_text(tree))
    plan = {"source_format": version, "transport_format": header[2], "requires_reorganization": True,
            "enumeration": {"name": enum["name"], "id": first,
                            "values": [{"id": int(v[0]), "name": v[1], "caption": v[4]} for v in values]},
            "attribute": {"catalog": catalog, "catalog_id": int(record[0]), "id": end - 1,
                          "name": attr["name"], "type": "Перечисление." + enum["name"],
                          "type_id": first, "periodic": False, "use": "element", "backfill": False},
            "browser": {**col, "document_id": metadata.number("O", document)}}
    return payload, plan


def verify(metadata: Metadata, plan):
    item, kind = plan["attribute"], plan["enumeration"]
    require(metadata.number("B", item["catalog"]) == item["catalog_id"] and
            metadata.number("O", plan["browser"]["document"]) == plan["browser"]["document_id"],
            "изменились идентификаторы справочника или документа")
    require(metadata.number("E", kind["name"]) == kind["id"], "неверный номер перечисления")
    require(metadata.enum_values(kind["name"]) == {v["name"].casefold(): v["name"] for v in kind["values"]},
            "неверный состав перечисления")
    enum = next(r for r in metadata._section("EnumList")[1:] if int(r[0]) == kind["id"])
    values = section(enum, "EnumVal")[1:]
    require([r[:2] for r in values] == [[str(v["id"]), v["name"]] for v in kind["values"]],
            "изменились номера или порядок значений перечисления")
    field = metadata.attributes("Справочник", item["catalog"]).get(item["name"].casefold())
    require(field and field.code == "E" and field.number == kind["id"] == item["type_id"]
            and field.use == ("element",),
            "реквизит элемента не прочитан обратно")
    catalog = next(r for r in metadata._section("SbCnts")[1:] if int(r[0]) == item["catalog_id"])
    attr = next(r for r in section(catalog, "Params")[1:] if r[1] == field.name)
    require(attr[0] == str(item["id"]) and attr[8:] == ["0", "0", "0", "1", "0", "0", "1", "0", "0"],
            "изменился номер или свойства реквизита")
    identifiers(metadata._tree)


def browser_change(text, module_text, metadata, plan):
    from .lint77 import Source, parse
    spec = plan["browser"]
    tree, _, controls = form._structure(text)
    browser = section(tree, "Browser")
    fixed = section(browser, "Fixed")
    require(len(browser) == 5 and len(form._browser(tree)) == 1 and browser[2] == "1" and
            isinstance(browser[1], str) and browser[1].isdigit() and int(browser[1]) < len(controls),
            "неподдерживаемая структура Browser")
    rows = fixed[1:]
    require(rows and all(isinstance(row, list) and len(row) == 22 and all(isinstance(x, str) for x in row)
                         and NUMBER.fullmatch(row[4]) and row[7] for row in rows), "неизвестный формат Fixed")
    by_name = {row[7].casefold(): row for row in rows}
    ids = {int(row[4]) for row in rows}
    require(len(ids) == len(rows) == len(by_name), "повтор номера или имени колонки")
    require(spec["name"].casefold() not in by_name and not any(
        row[1].strip().casefold() == spec["caption"].casefold() for row in rows), "колонка уже существует")
    require(spec["name"].casefold() not in {r[form.IDENTIFIER].casefold() for r in controls[1:]},
            "имя колонки занято элементом формы")
    doc = next(r for r in metadata._section("Documents")[1:] if int(r[0]) == spec["document_id"])
    numbers = {row[1].casefold(): row[0] for row in section(doc, TABLE)[1:]}
    for key in ("after", "preserve"):
        name = spec[key].casefold()
        require(name in by_name and by_name[name][8] == numbers[name], f"нет привязки колонки {spec[key]}")
    require(spec["after"].casefold() != spec["preserve"].casefold(), "совпадают изменяемая и защищённая колонки")
    symbols = parse(Source("Форма", "Форма", module_text)).symbols
    for key in ("function", "procedure"):
        symbol = symbols.get(spec[key].casefold())
        require(symbol and not symbol.forward and symbol.kind == key and all(symbol.optional),
                f"нет обработчика без обязательных аргументов {spec[key]} ({key})")
    anchor = by_name[spec["after"].casefold()]
    before = anchor[6]
    call = spec["procedure"] + "()"
    require(call.casefold() not in before.casefold(), f"вызов {call} уже присутствует")
    anchor[6] = before + (";" if before.strip() and not before.rstrip().endswith(";") else "") + call
    # Field 4 is local to Browser.Fixed. Field 8 is zero for a computed STATIC.
    next_id = max(ids) + 1
    require(next_id <= 65535, "нет свободного номера колонки")
    row = ["4", spec["caption"], "72", "STATIC", str(next_id), "", spec["function"] + "()", spec["name"],
           "0", "2", "80", "0", "0", "0", "2", "", "1", "268451840", "", spec["caption"], "", "0"]
    fixed.insert(fixed.index(anchor) + 1, row)
    result = form.serialize_dialog(tree)
    require(form._structure(result)[0] == tree, "ошибка обратного чтения Browser")
    spec.update(id=next_id, type="computed string", formula=row[6], formula_before=before, formula_after=anchor[6])
    return result
