"""Binary 1C 7.7 MOXCEL worksheets. Coordinates in the public JSON start at one."""

from dataclasses import dataclass
import re
import struct


def number(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}: требуется целое от {low} до {high}")
    return value


def keys(value, allowed):
    if not isinstance(value, dict) or value.keys() - set(allowed):
        raise ValueError(f"Ожидается объект с полями {', '.join(allowed)}")
    return value


def word(n):
    return struct.pack("<H", n)


def dword(n):
    return struct.pack("<I", n)


def count(n):
    return word(n) if n < 65535 else word(65535) + dword(n)


def string(s):
    if not isinstance(s, str) or "\0" in s:
        raise ValueError("Требуется строка Windows-1251 без NUL")
    raw = s.encode("cp1251")
    n = len(raw)
    prefix = bytes([n]) if n < 255 else b"\xff" + (word(n) if n < 65534 else word(65535) + dword(n))
    return prefix + raw


class Reader:
    def __init__(self, raw):
        self.raw = raw
        self.pos = 0

    def take(self, size):
        end = self.pos + size
        if end > len(self.raw):
            raise ValueError(f"Оборванный MOXCEL по смещению {self.pos}")
        data = self.raw[self.pos:end]
        self.pos = end
        return data

    def integer(self, size):
        return int.from_bytes(self.take(size), "little")

    def count(self):
        n = self.integer(2)
        return self.integer(4) if n == 65535 else n

    def string(self):
        n = self.integer(1)
        if n == 255:
            n = self.integer(2)
            if n == 65535:
                n = self.integer(4)
            elif n == 65534:
                raise ValueError("Unicode-строка в таблице Windows-1251")
        return self.take(n).decode("cp1251")

    def mapping(self, read):
        n = self.count()
        indices = [i for i, in struct.iter_unpack("<I", self.take(n * 4))]
        if self.count() != n or len(set(indices)) != n:
            raise ValueError(f"Неверный индекс таблицы по смещению {self.pos}")
        return {i: read() for i in indices}


def mapping(items, encode):
    return b"".join([count(len(items)), *(dword(i) for i in items), count(len(items)), *(encode(v) for v in items.values())])


# flag bit, offset in CSheetFormat, stored value range
STYLES = {
    "bold": (2, 12, (4, 7)), "italic": (3, 13, (0, 1)), "underline": (4, 14, (0, 1)),
    "align": (12, 15, {"left": 0, "right": 2, "justify": 4, "center": 6}),
    "text_color": (14, 24, 55), "background": (15, 25, 55),
    "border_left": (5, 18, 9), "border_top": (7, 19, 9), "border_right": (6, 20, 9), "border_bottom": (8, 21, 9),
}
MODES = ("text", "expression", "template", "formatted_template")


@dataclass
class Cell:
    header: bytearray
    text: str = ""
    formula: str = ""
    extra: bytes = b""

    @classmethod
    def read(cls, reader, size):
        header = bytearray(reader.take(size))
        flags = int.from_bytes(header[:4], "little")
        text = reader.string() if flags & (1 << 31) else ""
        formula = reader.string() if flags & (1 << 30) else ""
        extra = reader.take(reader.count()) if flags & (1 << 21) else b""
        return cls(header, text, formula, extra)

    def flagged(self, bit):
        return bool(self.header[bit // 8] & (1 << (bit % 8)))

    def flag(self, bit, on):
        mask = 1 << (bit % 8)
        if on:
            self.header[bit // 8] |= mask
        else:
            self.header[bit // 8] &= ~mask

    def encode(self):
        return b"".join((self.header, string(self.text) if self.flagged(31) else b"",
                         string(self.formula) if self.flagged(30) else b"",
                         count(len(self.extra)) + self.extra if self.flagged(21) else b""))

    def public(self):
        mode = self.header[27] if self.flagged(19) else 0
        result = {"text": self.text, "kind": MODES[mode] if mode < len(MODES) else mode}
        if self.flagged(30):
            result["drilldown"] = self.formula
        style = {}
        for name, (bit, offset, domain) in STYLES.items():
            if self.flagged(bit):
                v = self.header[offset]
                if isinstance(domain, tuple) and v in domain:
                    v = v == domain[1]
                if isinstance(domain, dict):
                    v = next((k for k, code in domain.items() if v == code), v)
                style[name] = v
        if self.flagged(1):
            style["font_size"] = -struct.unpack_from("<h", self.header, 10)[0] / 4
        if style:
            result["style"] = style
        return result

    def update(self, data):
        keys(data, ("text", "kind", "style", "drilldown"))
        for key, attr, bit in (("text", "text", 31), ("drilldown", "formula", 30)):
            if key in data:
                string(data[key])
                setattr(self, attr, data[key])
                self.flag(bit, bool(data[key]))
        if "kind" in data:
            self.header[27] = MODES.index(data["kind"])
            self.flag(19, True)
        style = keys(data.get("style", {}), (*STYLES, "font_size"))
        for name, v in style.items():
            if name == "font_size":
                if v is not None:
                    if type(v) not in (int, float) or not 0 < v <= 8192 or int(v * 4) != v * 4:
                        raise ValueError("font_size задаётся в пунктах с шагом 0.25")
                    struct.pack_into("<h", self.header, 10, -int(v * 4))
                self.flag(1, v is not None)
                continue
            bit, offset, domain = STYLES[name]
            self.flag(bit, v is not None)
            if v is None:
                continue
            if isinstance(domain, tuple):
                if type(v) is not bool:
                    raise ValueError(f"{name}: требуется true или false")
                v = domain[v]
            elif isinstance(domain, dict):
                if not isinstance(v, str) or v not in domain:
                    raise ValueError(f"{name}: {', '.join(domain)}")
                v = domain[v]
            else:
                number(v, 0, domain, name)
            self.header[offset] = v


def address(key):
    match = re.fullmatch(r"R([1-9][0-9]*)C([1-9][0-9]*)", key)
    if not match:
        raise ValueError(f"Адрес ячейки: ожидается R1C1, получено {key!r}")
    return tuple(number(int(x), 1, 2**31-1, key) - 1 for x in match.groups())


@dataclass
class Sheet:
    version: int
    cols: int
    rows: int
    objects: int
    defaults: Cell
    dictionaries: bytes
    headers: list
    widths: dict
    lines: dict
    drawings: bytes
    merges: bytes
    sections: list
    breaks: list
    areas: list

    @property
    def size(self):
        return {2: 28, 6: 30, 7: 32}[self.version]

    @classmethod
    def empty(cls):
        default = Cell(bytearray(30))
        default.flag(11, True)
        default.header[6] = 72
        return cls(6, 0, 0, 0, default, bytes(8), [Cell(bytearray(30)) for _ in range(2)],
                   {}, {}, word(0), word(0), [{}, {}], [[], []], [])

    @classmethod
    def read(cls, raw):
        r = Reader(raw)
        if r.take(11) != b"MOXCEL" + bytes(5):
            raise ValueError("Требуется двоичный MXL платформы 1С 7.7")
        version = r.integer(2)
        if version not in (2, 6, 7):
            raise ValueError(f"Версия MOXCEL {version}: поддерживаются 2, 6 и 7")
        cols, rows, objects = struct.unpack("<III", r.take(12))
        def cell():
            return Cell.read(r, {2: 28, 6: 30, 7: 32}[version])
        defaults = cell()
        start = r.pos
        r.mapping(lambda: r.take(60))  # LOGFONTA
        r.mapping(r.string)
        dictionaries = raw[start:r.pos]
        headers = [cell(), cell()]
        widths = r.mapping(cell)
        lines = r.mapping(lambda: (cell(), r.mapping(cell)))
        start = r.pos
        first_ole = True
        for _ in range(r.count()):
            fmt = cell()
            kind = r.integer(4)
            r.take(36)
            if kind == 4 and fmt.flagged(19):
                if first_ole:
                    r.take(18)
                    first_ole = False
                r.take(20)
                r.take(r.integer(4))
            elif kind == 5 and fmt.flagged(19):
                r.take(4)
                r.take(r.integer(4))
            elif kind not in (1, 2, 3, 4, 5):
                raise ValueError(f"Неизвестный графический объект MOXCEL {kind}")
        if version == 2 and r.count():
            raise ValueError("Неподдерживаемое окончание блока рисунков MOXCEL 2")
        drawings = raw[start:r.pos]
        start = r.pos
        r.take(16 * r.count())
        merges = raw[start:r.pos]
        sections = []
        for axis in range(2):
            spans = {}
            for _ in range(r.count()):
                first, last, level = struct.unpack("<III", r.take(12))
                name = r.string()
                if name in spans:
                    raise ValueError(f"Повтор секции {name!r}")
                spans[name] = (first, last, level)
            sections.append(spans)
        breaks = [[r.integer(4) for _ in range(r.count())] for axis in range(2)]
        areas = [(r.string(), r.take(28)) for _ in range(r.integer(4))] if version != 2 else []
        if r.pos != len(raw):
            raise ValueError(f"Нераспознанные данные MOXCEL по смещению {r.pos}")
        return cls(version, cols, rows, objects, defaults, dictionaries, headers, widths, lines,
                   drawings, merges, sections, breaks, areas)

    def encode(self):
        data = [b"MOXCEL" + bytes(5), struct.pack("<HIII", self.version, self.cols, self.rows, self.objects),
                self.defaults.encode(), self.dictionaries, *(c.encode() for c in self.headers),
                mapping(self.widths, Cell.encode),
                mapping(self.lines, lambda row: row[0].encode() + mapping(row[1], Cell.encode)),
                self.drawings, self.merges]
        for spans in self.sections:
            data.append(count(len(spans)))
            data.extend(struct.pack("<III", *span) + string(name) for name, span in spans.items())
        for stops in self.breaks:
            data.append(count(len(stops)))
            data.extend(dword(i) for i in stops)
        if self.version != 2:
            data.append(dword(len(self.areas)))
            data.extend(string(name) + fields for name, fields in self.areas)
        return b"".join(data)

    def public(self):
        merges = Reader(self.merges)
        ranges = []
        for _ in range(merges.count()):
            left, top, right, bottom = struct.unpack("<4i", merges.take(16))
            ranges.append([f"R{top+1}C{left+1}", f"R{bottom+1}C{right+1}"])
        areas = {}
        for name, raw in self.areas:
            kind, _, _, left, top, right, bottom = struct.unpack("<7i", raw)
            areas[name] = {"kind": kind, "range": [f"R{top+1}C{left+1}", f"R{bottom+1}C{right+1}"]}
        return {"version": self.version, "rows": self.rows, "columns": self.cols,
                "cells": {f"R{r+1}C{c+1}": cell.public() for r, (_, cells) in self.lines.items() for c, cell in cells.items()},
                "column_widths": {str(i+1): struct.unpack_from("<H", c.header, 6)[0]
                                  for i, c in self.widths.items() if c.flagged(11)},
                "row_heights": {str(i+1): struct.unpack_from("<H", c.header, 4)[0]
                                for i, (c, _) in self.lines.items() if c.flagged(10)},
                "sections": {axis: {name: [s+1, e+1] for name, (s,e,_) in spans.items()}
                             for axis, spans in zip(("columns", "rows"), self.sections)},
                "page": {k: cell.text for k, cell in zip(("header", "footer"), self.headers)},
                "merged_ranges": ranges, "areas": areas}

    def update_sizes(self, changes, rows):
        if not isinstance(changes, dict):
            raise ValueError("Размеры задаются объектом номер → размер")
        for key, value in changes.items():
            if not re.fullmatch("[1-9][0-9]*", key):
                raise ValueError(f"Некорректный номер: {key}")
            i = number(int(key), 1, 2**31-1, key) - 1
            number(value, 0, 65535, key)
            if rows:
                fmt, _ = self.lines.setdefault(i, (Cell(bytearray(self.size)), {}))
                self.rows = max(self.rows, i+1)
                bit, offset = 10, 4
            else:
                fmt = self.widths.setdefault(i, Cell(bytearray(self.size)))
                self.cols = max(self.cols, i+1)
                bit, offset = 11, 6
            fmt.flag(bit, True)
            struct.pack_into("<H", fmt.header, offset, value)

    def rectangle(self, bounds):
        if not isinstance(bounds, list) or len(bounds) != 2 or not all(isinstance(x, str) for x in bounds):
            raise ValueError("Область задаётся двумя адресами [R1C1, R2C2]")
        top, left = address(bounds[0])
        bottom, right = address(bounds[1])
        if not (top <= bottom < self.rows and left <= right < self.cols):
            raise ValueError(f"Область вне таблицы: {bounds}")
        return left, top, right, bottom

    def update_areas(self, changes):
        if self.version == 2 or not isinstance(changes, dict):
            raise ValueError("Для areas требуется объект имя → границы и формат MOXCEL 6 или 7")
        areas = dict(self.areas)
        for name, bounds in changes.items():
            if not name.isidentifier():
                raise ValueError(f"Требуется идентификатор области: {name}")
            if bounds is None:
                areas.pop(name, None)
                continue
            prefix = areas.get(name, struct.pack("<3i", 1, 0, 3))[:12]
            if prefix[:4] != dword(1):
                raise ValueError(f"Область {name} не является прямоугольной")
            areas[name] = prefix + struct.pack("<4i", *self.rectangle(bounds))
        self.areas = list(areas.items())

    def update(self, data):
        keys(data, ("cells", "sections", "page", "areas", "column_widths", "row_heights", "merged_ranges"))
        self.update_sizes(data.get("column_widths", {}), rows=False)
        self.update_sizes(data.get("row_heights", {}), rows=True)
        cells = data.get("cells", {})
        if not isinstance(cells, dict):
            raise ValueError("cells: требуется объект R1C1 → описание")
        for key, changes in cells.items():
            row, col = address(key)
            if changes is None:
                if row in self.lines:
                    self.lines[row][1].pop(col, None)
                continue
            if row not in self.lines:
                self.lines[row] = Cell(bytearray(self.size)), {}
            line = self.lines[row][1]
            if col not in line:
                line[col] = Cell(bytearray(self.size))
            line[col].update(changes)
            self.rows, self.cols = max(self.rows, row+1), max(self.cols, col+1)
        if "areas" in data:
            self.update_areas(data["areas"])
        if "merged_ranges" in data:
            if not isinstance(data["merged_ranges"], list):
                raise ValueError("merged_ranges: требуется список прямоугольных областей")
            rects = []
            for bounds in data["merged_ranges"]:
                left, top, right, bottom = self.rectangle(bounds)
                if any(left <= r and right >= l and top <= b and bottom >= t for l, t, r, b in rects):
                    raise ValueError(f"Пересекающиеся объединения ячеек: {bounds}")
                rects.append((left, top, right, bottom))
            self.merges = count(len(rects)) + b"".join(struct.pack("<4i", *rect) for rect in rects)
        for axis, changes in keys(data.get("sections", {}), ("rows", "columns")).items():
            if not isinstance(changes, dict):
                raise ValueError("sections: требуется объект имя → границы")
            spans = self.sections[int(axis == "rows")]
            for name, bounds in changes.items():
                if not name.strip():
                    raise ValueError("Требуется имя секции")
                string(name)
                if bounds is None:
                    spans.pop(name, None)
                    continue
                if not isinstance(bounds, list) or len(bounds) != 2:
                    raise ValueError("Границы секции: [начало, конец]")
                limit = self.rows if axis == "rows" else self.cols
                first = number(bounds[0], 1, limit, name)
                last = number(bounds[1], first, limit, name)
                spans[name] = (first-1, last-1, spans.get(name, (0, 0, 0))[2])
        page = keys(data.get("page", {}), ("header", "footer"))
        for i, name in enumerate(("header","footer")):
            if name in page:
                self.headers[i].update({"text": page[name]})
