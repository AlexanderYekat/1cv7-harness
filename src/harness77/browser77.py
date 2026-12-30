"""Read-only Browser.Fixed profile for document forms."""

from . import form77, metadata77
from .ert_module import ErtError


def _one(tree, name):
    matches = [s for s in tree if isinstance(s, list) and s[:1] == [name]]
    if len(matches) != 1:
        raise ErtError(name)
    return matches[0]


def columns(tree, controls, metadata, document):
    """Never use a column number as a field ID or export either as a stable key."""
    if not any(isinstance(s, list) and s[:1] == ["Browser"] for s in tree):
        return
    browser = _one(tree, "Browser")
    if (len(browser) != 5 or len(form77._browser(tree)) != 1 or browser[2] != "1" or
            not isinstance(browser[1], str) or not browser[1].isdigit() or int(browser[1]) >= len(controls)):
        raise ErtError("Browser")
    rows = _one(browser, "Fixed")[1:]
    if not rows or not all(isinstance(r, list) and len(r) == 22 and all(isinstance(x, str) for x in r)
                           and metadata77.NUMBER.fullmatch(r[4]) and int(r[4]) <= 65535 and r[7]
                           and r[3] in ("STATIC", "1CEDIT", "BMASKED", "CHECKBOX", "COMBOBOX")
                           for r in rows):
        raise ErtError("Fixed")
    if len({r[7].casefold() for r in rows}) != len(rows) or len({r[4] for r in rows}) != len(rows):
        raise ErtError("Fixed")
    records = metadata._section("Documents")[1:]
    record = _one(records, str(metadata.number("O", document)))
    table = _one(record, "Table Fields")[1:]
    fields = metadata.attributes("Документ", document)
    for row in rows:
        name, number = row[7], row[8]
        field = fields.get(name.casefold())
        binding = "unverified"
        if row[3] == "STATIC" and number == "0" and row[6] and field is None:
            binding = "computed"
        elif (number != "0" and field and field.part == "Table Fields" and
              [r[1] for r in table if r[0] == number] == [field.name] and
              (field.code not in metadata77.TYPES or
               metadata77.type_name(field.code, field.number, metadata) is not None)):
            binding = "stored"
        yield {"kind": "column", "name": name, "caption": row[1], "formula": row[6], "binding": binding}
