"""Read, patch and check a standalone MXL or a worksheet in a 7.7 workbook."""

import json
from pathlib import Path
import struct

from .artifacts import _destination, _input, _publish
from .ert_module import CompoundFile, DirectoryEntry, ENDOFCHAIN, NOSTREAM
from .lint77 import cfb_paths
from .moxcel77 import SIGNATURE, worksheets
from .worksheet77 import Cell, Sheet, address, keys, number


def load_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Повтор ключа JSON {key}")
            result[key] = value
        return result
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique)


class Workbook:
    def __init__(self, raw):
        self.raw = raw
        self.compound = None
        self.sheets = {}
        self.folders = {}
        if raw.startswith(SIGNATURE):
            self.sheets[""] = (None, "")
            return
        c = self.compound = CompoundFile(raw)
        paths = {path: c.directory_entries[i] for i, path in cfb_paths(c).items()}
        for path, entry in paths.items():
            if entry.object_type == 2 and entry.name == "Container.Contents":
                parent = path.removesuffix("Container.Contents")
                contents = c.read_stream(entry)
                if (b'"Moxcel.Worksheet"' in contents or parent + "MD Programm text" in paths
                        or parent.endswith("/WorkBook/")):
                    self.folders[parent.rstrip("/")] = entry
                for name, title in worksheets(contents):
                    full = parent + name
                    if full not in paths or paths[full].object_type != 2 or full in self.sheets:
                        raise ValueError(f"Некорректный указатель на лист {full}")
                    self.sheets[full] = (paths[full], title)

    def select(self, path):
        if path is None and len(self.sheets) == 1:
            path = next(iter(self.sheets))
        if path not in self.sheets:
            raise ValueError("Выберите путь листа через --sheet из вывода print-form sheets")
        return path

    def contents(self, path):
        return self.compound.read_stream(self.sheets[path][0]) if self.compound else self.raw

    def add_sheet(self, folder, title):
        if folder not in self.folders:
            raise ValueError("Укажите путь книги из print-form books через --workbook")
        if not title.strip() or any(ord(ch) < 32 for ch in title):
            raise ValueError("Требуется непустой заголовок листа без управляющих символов")
        title_raw = title.replace('"', '""').encode("cp1251")
        descriptor = self.folders[folder]
        contents = self.compound.read_stream(descriptor)
        if any(title.casefold() == other.casefold() for _, other in worksheets(contents)):
            raise ValueError(f"В книге уже есть лист {title}")
        paths = cfb_paths(self.compound)
        siblings = [self.compound.directory_entries[i] for i, p in paths.items() if p.rpartition("/")[0] == folder]
        names = {e.name.upper() for e in siblings}
        n = 1
        while f"PAGE.{n:X}" in names:
            n += 1
        name = f"Page.{n:X}"
        trimmed = contents.rstrip()
        if not trimmed.endswith(b"}") or not trimmed.lstrip().startswith(b'{"Container.Contents"'):
            raise ValueError("Нераспознанный Container.Contents")
        end = len(trimmed) - 1
        added = b',{"Moxcel.Worksheet","' + name.encode() + b'","' + title_raw + b'",""}'
        entries = self.compound.directory_entries
        owner = entries[next(i for i,p in paths.items() if p == folder)] if folder else entries[0]
        i = next((e.entry_id for e in entries if e.object_type == 0), len(entries))
        raw = bytearray(128)
        encoded = name.encode("utf-16le")
        raw[:len(encoded)] = encoded
        struct.pack_into("<HBBIII", raw, 64, len(encoded)+2, 2, 1, NOSTREAM, NOSTREAM, NOSTREAM)
        entry = DirectoryEntry(i, name, 2, ENDOFCHAIN, 0, raw)
        entries[i:i+1] = [entry]
        siblings.append(entry)
        siblings.sort(key=lambda e: (len(e.name.encode("utf-16le")), e.name.upper().encode("utf-16be")))
        # A median tree has two adjacent leaf levels. Colour its incomplete bottom
        # level red so every root-to-NIL path has the same black height.
        red_level = (len(siblings)+1).bit_length()-1
        def subtree(lo, hi, level):
            if lo >= hi:
                return NOSTREAM
            mid = (lo+hi)//2
            node = siblings[mid]
            node.raw[67] = int(level != red_level)
            struct.pack_into("<II", node.raw, 68, subtree(lo, mid, level+1), subtree(mid+1, hi, level+1))
            return node.entry_id
        struct.pack_into("<I", owner.raw, 76, subtree(0, len(siblings), 0))
        path = (folder + "/" if folder else "") + name
        self.sheets[path] = entry, title
        return path, {descriptor.entry_id: contents[:end] + added + contents[end:]}

    def replace(self, path, payload, replacements):
        if not self.compound:
            return payload
        entry = self.sheets[path][0]
        replacements[entry.entry_id] = payload
        raw = self.compound.rebuild(replacements)
        rebuilt = CompoundFile(raw)
        if cfb_paths(rebuilt) != cfb_paths(self.compound):
            raise ValueError("Изменился каталог контейнера")
        for other in self.compound.directory_entries:
            if other.object_type == 2:
                expected = replacements.get(other.entry_id)
                if expected is None:
                    expected = self.compound.read_stream(other)
                if rebuilt.read_stream(rebuilt.directory_entries[other.entry_id]) != expected:
                    raise ValueError(f"Поток после сборки отличается: {other.name}")
        return raw


def check(sheet, expected):
    keys(expected, ("cells",))
    cells = expected.get("cells")
    if not isinstance(cells, dict) or not cells:
        raise ValueError("Укажите эталон хотя бы одной ячейки в cells")
    differences = []
    for key, wanted in cells.items():
        row, col = address(key)
        props = {"text": wanted} if isinstance(wanted, str) else wanted
        keys(props, ("text", "style"))
        if not props or ("text" in props and not isinstance(props["text"], str)):
            raise ValueError(f"Некорректный эталон {key}")
        if "style" in props:
            style = props["style"]
            if not isinstance(style, dict) or not style or any(v is None for v in style.values()):
                raise ValueError(f"{key}: требуется непустой эталон style со значениями")
            Cell(bytearray(sheet.size)).update({"style": style})
        actual_cell = sheet.lines.get(row, (None, {}))[1].get(col)
        actual = actual_cell.public() if actual_cell else {}
        if row >= sheet.rows or col >= sheet.cols:
            differences.append(dict(cell=key, reason="outside_sheet", expected=wanted))
            continue
        if actual.get("kind", "text") != "text":
            differences.append(dict(cell=key, reason="unresolved_expression", actual=actual))
            continue
        if "text" in props and props["text"] != actual.get("text", ""):
            differences.append(dict(cell=key, field="text", expected=props["text"], actual=actual.get("text", "")))
        if "style" in props:
            for name, value in props["style"].items():
                observed = actual.get("style", {}).get(name)
                if observed != value or (isinstance(observed, bool) != isinstance(value, bool)):
                    differences.append(dict(cell=key, field=name, expected=value, actual=observed))
    return {"passed": not differences, "checked": len(cells), "differences": differences}


def add_commands(commands):
    specs = {
        "books": "Перечислить книги ERT/MD, в которые можно добавить лист",
        "sheets": "Перечислить листы ERT/MD",
        "read": "Прочитать макет или сформированную таблицу в JSON",
        "create": "Создать MXL или заполнить лист в копии ERT/MD",
        "edit": "Изменить ячейки и секции в копии MXL/ERT/MD",
        "check": "Проверить текст и оформление ячеек сформированного MXL",
        "page-setup": "Получить вызов ПараметрыСтраницы для модуля 1С",
    }
    for action, help_text in specs.items():
        cmd = commands.add_parser(action, help=help_text)
        if action in ("create", "edit", "page-setup"):
            cmd.add_argument("--spec", required=True, type=Path, help="Описание или изменения в JSON")
        if action == "create":
            cmd.add_argument("--container", type=Path, help="Исходная ERT/MD с листом для макета")
            cmd.add_argument("--new-sheet", help="Добавить лист с таким заголовком")
            cmd.add_argument("--workbook", help="Книга для нового листа из print-form books, корень ERT по умолчанию")
        elif action != "page-setup":
            cmd.add_argument("input", type=Path)
        if action in ("create", "edit", "read"):
            cmd.add_argument("--sheet", help="Полный путь потока из print-form sheets")
        if action in ("create", "edit"):
            cmd.add_argument("--output", required=True, type=Path)
        if action == "check":
            cmd.add_argument("--expect", required=True, type=Path)


def page_setup(data):
    fields = dict(orientation=(1, 2), scale=(1, 1000), collate=(0, 1), left=(0, 1000),
                  right=(0, 1000), top=(0, 1000), bottom=(0, 1000), header=(0, 1000),
                  footer=(0, 1000), auto_scale=(0, 1), monochrome=(0, 1))
    if not keys(data, fields):
        raise ValueError("Требуется хотя бы один параметр страницы")
    args = [str(number(data[k], *bounds, k)) if k in data else "" for k, bounds in fields.items()]
    return {"source": "Таб.ПараметрыСтраницы(" + ",".join(args + [""]) + ");"}


def run(args):
    inputs = []
    def read(path):
        item = _input(path)
        inputs.append(item)
        return item[1]

    cmd = args.command
    if cmd == "page-setup":
        return page_setup(load_json(read(args.spec)))
    book = None
    if cmd != "create" or args.container:
        book = Workbook(read(args.container if cmd == "create" else args.input))
    if cmd == "create" and book and not book.compound:
        raise ValueError("--container требует ERT или MD")
    if cmd == "sheets":
        return [{"path": path, "title": title} for path, (_, title) in book.sheets.items()]
    if cmd == "books":
        return list(book.folders)
    if cmd == "check" and book.compound:
        raise ValueError("Для проверки значений передайте сохранённый результат в MXL")
    replacements = {}
    if cmd == "create" and args.new_sheet is not None:
        if not book or not book.compound or args.sheet is not None:
            raise ValueError("--new-sheet требует --container и несовместим с --sheet")
        path, replacements = book.add_sheet(args.workbook or "", args.new_sheet)
    else:
        if cmd == "create" and args.workbook is not None:
            raise ValueError("--workbook требует --new-sheet")
        path = book.select(getattr(args, "sheet", None)) if book else ""
    if not book and args.sheet:
        raise ValueError("--sheet требует --container")
    sheet = Sheet.empty() if cmd == "create" else Sheet.read(book.contents(path))
    if cmd == "read":
        return sheet.public()
    if cmd == "check":
        return check(sheet, load_json(read(args.expect)))
    sheet.update(load_json(read(args.spec)))
    payload = sheet.encode()
    raw = book.replace(path, payload, replacements) if book else payload
    def verify(disk):
        observed = Workbook(disk).contents(path)
        if observed != payload or Sheet.read(observed).encode() != payload:
            raise ValueError("Лист после обратного чтения отличается")
    return _publish(_destination(args.output), raw, verify, inputs)
