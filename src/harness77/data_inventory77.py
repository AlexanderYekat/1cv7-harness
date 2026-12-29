"""Structural inventory for the local DDV7120 pilot. No record reader."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct

from . import metadata77 as md
from .ert_module import DIFSECT, ENDOFCHAIN, FATSECT, FREESECT


class Blocked(ValueError):
    """Only constant reason codes may cross the local report boundary."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":")).encode("utf-8") + b"\n"


def fingerprint(structure):
    return hashlib.sha256(encode(structure)).hexdigest()


def local_path(value):
    """Check lexical components before any operation that could follow a link."""
    path = Path(value)
    require(".." not in path.parts and not (path.anchor and not path.is_absolute()), "unsafe_path")
    path = Path.cwd() / path
    require(not path.anchor.startswith(("\\\\", "//")), "unsafe_path")
    for part in path.parts[1:]:
        require(":" not in part and not part.endswith((" ", ".")) and
                not re.fullmatch(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?", part), "unsafe_path")
    return path


def checked(path, *, directory=False):
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        info = current.lstat()
        require(not stat.S_ISLNK(info.st_mode) and
                not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                "link")
        if current != path or directory:
            require(stat.S_ISDIR(info.st_mode), "not_directory")
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "not_regular")
    require(path != Path(path.anchor) and path.resolve(strict=True) == path, "unsafe_path")
    return info


def identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def opened(path, expected):
    require(identity(checked(path)) == expected, "snapshot_changed")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_dev, info.st_ino, info.st_size) == expected[:3], "snapshot_changed")
        if os.name == "posix":
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        yield fd
        require(identity(checked(path)) == expected, "snapshot_changed")
    finally:
        os.close(fd)


def read_exact(fd, size):
    data = os.read(fd, size)
    require(len(data) == size, "short_read")
    return data


def small_file(path, expected, limit):
    require(0 < expected[2] <= limit, "size_limit")
    with opened(path, expected) as fd:
        return read_exact(fd, expected[2])


class _MainStream(md.CompoundFile):
    """CFB v3 directory parser with a checked allocation map and no eager stream reads."""

    def __init__(self, fd, size):
        self.fd, self.size = fd, size
        self.used, self.mini_used = set(), set()
        self.regular = {}
        require(512 <= size <= 256 * 1024**2 and size % 512 == 0, "md_size")
        header = read_exact(fd, 512)
        cutoff, first_mini, count = struct.unpack_from("<III", header, 0x38)
        # The portable schema fixtures use only regular sectors, even for short streams.
        require(cutoff == 4096 or (cutoff == 0 and first_mini == ENDOFCHAIN and not count), "md_cutoff")
        super().__init__(header)
        self._check_directory()
        self.main_chain = None
        for entry in self.directory_entries[1:]:
            if entry.object_type == 2:
                if entry.size < self.mini_stream_cutoff:
                    chain = self._claim(entry.start_sector, (entry.size + 63) // 64, mini=True)
                else:
                    chain = self.regular[entry.entry_id]
                if entry.name.casefold() == md.STREAM.casefold():
                    require(self.main_chain is None and entry.name == md.STREAM, "md_stream")
                    self.main_chain = chain

    def _check_directory(self):
        """Each live entry must have exactly one path from the root before payload I/O."""
        entries = self.directory_entries
        no_stream = 0xFFFFFFFF
        left, right, child = struct.unpack_from("<III", entries[0].raw, 68)
        require(left == right == no_stream, "md_directory")
        seen = {0}
        pending = [child]
        while pending:
            index = pending.pop()
            if index == no_stream:
                continue
            require(index < len(entries) and index not in seen, "md_directory")
            seen.add(index)
            entry = entries[index]
            require(entry.object_type in (1, 2) and entry.name, "md_directory")
            left, right, child = struct.unpack_from("<III", entry.raw, 68)
            pending.extend((left, right))
            if entry.object_type == 1:
                pending.append(child)
            else:
                require(child == no_stream, "md_directory")
        require(all(not entry.object_type or entry.entry_id in seen for entry in entries),
                "md_directory")

    def _sector(self, sector_id):
        start = (sector_id + 1) * 512
        require(512 <= start <= self.size - 512, "md_sector")
        os.lseek(self.fd, start, os.SEEK_SET)
        return read_exact(self.fd, 512)

    def _read_fat(self):
        count, extra = self._u32(0x2C), self._u32(0x48)
        require(0 < count <= (self.size // 512 + 126) // 128 and
                extra == (max(0, count - 109) + 126) // 127, "md_difat")
        ids = list(struct.unpack_from("<109I", self.data, 0x4C))
        current = self._u32(0x44)
        for _ in range(extra):
            require(current not in self.used, "md_difat")
            self.used.add(current)
            *more, current = struct.unpack("<128I", self._sector(current))
            ids.extend(more)
        require(current == ENDOFCHAIN and all(i == FREESECT for i in ids[count:]), "md_difat")
        ids = ids[:count]
        require(len(set(ids)) == count and self.used.isdisjoint(ids), "md_fat")
        fat = [value for i in ids for value in struct.unpack("<128I", self._sector(i))]
        require(len(fat) >= self.size // 512 - 1 and all(fat[i] == FATSECT for i in ids)
                and all(fat[i] == DIFSECT for i in self.used), "md_fat")
        self.used.update(ids)
        return fat

    def _claim(self, start, count, mini=False):
        """Validate exact length, termination and exclusive ownership before any payload I/O."""
        table, used = (self.mini_fat, self.mini_used) if mini else (self.fat, self.used)
        limit = self.directory_entries[0].size // 64 if mini else self.size // 512 - 1
        chain = []
        current = start
        while current != ENDOFCHAIN:
            require((count is None or len(chain) < count) and current < min(limit, len(table))
                    and current not in used, "md_chain")
            used.add(current)
            chain.append(current)
            current = table[current]
        require(count is None or len(chain) == count, "md_chain")
        return chain

    def _read_regular_stream(self, start_sector, size=None):
        # CompoundFile requests the directory first, then the root mini stream.
        if size is not None:
            require(size % 64 == 0 and (self.mini_stream_cutoff or not size), "md_mini")
            return self.regular[0]
        directory = bytearray()
        for sector in self._claim(start_sector, None):
            block = self._sector(sector)
            # Reserve declared regular streams as soon as their directory
            # entries are available, before following the directory or MiniFAT.
            for offset in range(0, 512, 128):
                kind = block[offset + 66]
                start, length = struct.unpack_from("<IQ", block, offset + 116)
                if kind == 5 or (kind == 2 and length >= self.mini_stream_cutoff):
                    entry_id = (len(directory) + offset) // 128
                    self.regular[entry_id] = self._claim(start, (length + 511) // 512)
            directory.extend(block)
        return directory

    def _read_mini_fat(self):
        chain = self._claim(self._u32(0x3C), self._u32(0x40))
        return [value for i in chain for value in struct.unpack("<128I", self._sector(i))]

    def read_stream(self, entry):
        require(entry.name == md.STREAM and self.main_chain, "md_stream")
        mini = entry.size < self.mini_stream_cutoff
        remaining = entry.size
        chunks = []
        for index in self.main_chain:
            if mini:
                sector = self.mini_stream[index // 8]
                offset = (index % 8) * 64
            else:
                sector, offset = index, 0
            os.lseek(self.fd, (sector + 1) * 512 + offset, os.SEEK_SET)
            length = min(remaining, 64 if mini else 512)
            chunks.append(read_exact(self.fd, length))
            remaining -= length
        return b"".join(chunks)


def _listing(root):
    directory = identity(checked(root, directory=True))
    files = {}
    for path in root.iterdir():
        name = path.name.upper()
        require(path.name.isascii() and name not in files and
                (name in ("1CV7.MD", "1CV7.DD", "1CV7.ORD", "ORDNOCHK.PRM") or
                 re.fullmatch(r"[A-Z0-9_]{1,10}\.(DBF|CDX|FPT|DBT)", name)), "unknown_file")
        files[name] = (path, identity(checked(path)))
    require({"1CV7.MD", "1CV7.DD"} <= files.keys(), "missing_file")
    return directory, files


def _dbf(path, expected, columns):
    """Only the DD and fixed header together authorize another 32 bytes."""
    count = len(columns)
    require(1 <= count <= 255, "field_count")
    boundary = 33 + 32 * count
    with opened(path, expected) as fd:
        raw = read_exact(fd, 32)
        rows, offset, width = struct.unpack_from("<IHH", raw, 4)
        require(raw[0] == 3 and offset == boundary and width > 1 and
                width == 1 + sum(col["size"] for col in columns.values()) and
                expected[2] - offset - rows * width in (0, 1), "dbf_header")
        position = 1
        seen = set()
        for _ in range(count):
            # A premature terminator already ends the header, even when DD,
            # the declared offset and the total file size agree.
            first = read_exact(fd, 1)
            require(first != b"\r", "dbf_early_terminator")
            require(re.fullmatch(b"[A-Za-z0-9_]", first), "dbf_field")
            raw = first + read_exact(fd, 31)
            name = raw[:11].rstrip(b"\0").decode("ascii").upper()
            require(name in columns and name not in seen, "dbf_field")
            seen.add(name)
            col = columns[name]
            require((chr(raw[11]), raw[16], raw[17]) ==
                    (col["type"], col["size"], col["precision"]), "dbf_type")
            col["offset"] = position
            position += raw[16]
        require(position == width and read_exact(fd, 1) == b"\r", "dbf_terminator")
        return {"header": boundary, "width": width}


def _integer(value):
    require(isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value), "number")
    return int(value)


def _dictionary(data):
    lines = [line.strip() for line in data.decode("cp1251").splitlines() if line.strip()]
    require(lines and lines[0] == "D=DDV7120|", "dd_version")
    tables = {}
    table = None
    for line in lines[1:]:
        tag, sep, text = line.partition("=")
        parts = [s.strip() for s in text.split("|")]
        identifier = parts.pop(0)
        name = identifier.upper()
        if parts and parts[-1] == "":
            parts.pop()
        require(sep and identifier.isascii() and re.fullmatch("[A-Z0-9_]{1,10}", name), "dd_name")
        if tag == "T":
            require(name not in tables and len(parts) in (0, 1, 3), "dd_table")
            table = tables[name] = {"description": parts, "columns": {}, "indexes": {}}
        elif tag == "F" and table:
            require(name not in table["columns"] and len(parts) in (4, 7), "dd_field")
            label, code, length, scale, *binding = parts
            size, precision = _integer(length), _integer(scale)
            require((code == "C" and 1 <= size <= 254 and not precision)
                    or (code == "N" and 1 <= size <= 20 and (not precision or precision + 1 < size))
                    or (code == "D" and size == 8 and not precision)
                    or (code == "L" and size == 1 and not precision), "dd_type")
            table["columns"][name] = dict(label=label, type=code, size=size,
                                          precision=precision, binding=binding)
        elif tag == "I" and table:
            require(len(parts) == 1 and name not in table["indexes"], "dd_index")
            columns = [s.strip().upper() for s in parts[0].split(",")]
            require(len(columns) == len(set(columns)), "dd_index")
            table["indexes"][name] = columns
        else:
            raise Blocked("dd_record")
    for table in tables.values():
        require(0 < len(table["columns"]) <= 255 and
                all(set(cols) <= table["columns"].keys() for cols in table["indexes"].values()),
                "dd_columns")
    return tables


# Physical columns allowed without an SP definition. Each tuple specifies the
# DBF type, size (None for a variable text width) and semantic type.
_SYSTEM = {
    "ID": ("C", 9, "key"), "IDDOC": ("C", 9, "reference"), "PARENTID": ("C", 9, "reference"),
    "PARENTEXT": ("C", 9, "reference"), "CODE": ("C", None, "text"),
    "DESCR": ("C", None, "text"), "ISMARK": ("L", 1, "flag"), "ISFOLDER": ("L", 1, "flag"),
    "LINENO": ("N", 4, "number"), "DATE": ("D", 8, "date"), "DOCNO": ("C", None, "text"),
    "OBJID": ("C", 9, "reference"),
    "VALUE": ("C", None, "container"), "PERIOD": ("D", 8, "date"),
    "DEBKRED": ("L", 1, "flag"), "NAME": ("C", None, "text"),
}
# Table role -> mandatory and optional system fields.
_LAYOUT = {
    "SC": ("ID", "PARENTID PARENTEXT CODE DESCR ISMARK ISFOLDER"),
    "DH": ("IDDOC", ""), "DT": ("IDDOC LINENO", ""),
    "RA": ("IDDOC", "LINENO DEBKRED DATE"), "RG": ("PERIOD", ""),
    "1SJOURN": ("IDDOC", "DOCNO DATE ISMARK"),
    "1SCONST": ("ID OBJID DATE VALUE", ""), "1SUSERS": ("ID", "NAME"),
}
_CLASSES = {"SbCnts": "B", "Documents": "O", "Registers": "R", "Consts": "C", "EnumList": "E"}
_EXCLUDE_ONLY = ("ReportList", "CalcVars", "Journalisters")
_PARTS = {"Params": "SC", "Head Fields": "DH", "Table Fields": "DT",
          "Props": "RA", "Figures": "RA", "Flds": "RA", md.GENERAL: "1SJOURN"}


def _attribute(row, part, names):
    attr = md._attribute(row, part, names, part)
    require(all(isinstance(value, str) for value in row[8:]), "md_container")
    code, target = attr.code, attr.number
    length, scale = _integer(row[5]), _integer(row[6])
    require(_integer(row[7]) == target and (not target or code in ("B", "O", "E")), "md_kind")
    targets = []
    if code in ("B", "O", "E"):
        require(not length and not scale and (target or code != "E"), "md_reference")
        targets = sorted(f"{kind}{number}" for kind, number in names
                         if kind == code and (not target or number == target))
        require(targets, "missing_target")
        semantic, physical, size = "reference", "C", 9 if target else 13
    elif code == "S" and 1 <= length <= 254 and not scale:
        semantic, physical, size = "text", "C", length
    elif code == "N" and 1 <= length <= 20 and (not scale or scale + 1 < length):
        semantic, physical, size = "number", "N", length
    elif code == "D" and length in (0, 8) and not scale:
        semantic, physical, size = "date", "D", 8
    else:
        raise Blocked("md_type")
    require(part != "Figures" or semantic == "number", "resource_type")
    return dict(number=_integer(row[0]), name=attr.name, role=part, code=code, kind=target,
                length=length, precision=scale, type=physical, size=size, semantic=semantic,
                targets=targets, use=attr.use and list(attr.use), options=row[8:])


def _system_field(role, owner, column, col, objects, values):
    physical, size, semantic = _SYSTEM[column]
    require(col["type"] == physical and (size is None or size == col["size"])
            and not col["precision"], "system_field")
    targets, extra = [], {}
    if column in ("PARENTID", "PARENTEXT"):
        target = owner if column == "PARENTID" else objects[owner]["owner"]
        require(target, "catalog_owner")
        targets = [target]
    elif column == "IDDOC":
        # One identity in the journal. Headers, lines and movements reuse it.
        if role == "1SJOURN":
            semantic = "key"
        elif role == "DH":
            targets = ["1SJOURN"]
        elif role == "DT":
            targets = [owner]
        elif role == "RA":
            targets = sorted(key for key, obj in objects.items() if obj["code"] == "O")
    elif role == "1SCONST" and column == "ID":
        semantic = "container"  # identifies the VALUE variant
    elif column == "OBJID":
        extra["owners_by_variant"] = {str(field["number"]): key if field["role"] == "periodic" else None
                                      for key, field in values}
        targets = sorted(set(extra["owners_by_variant"].values()) - {None})
        if not targets:
            semantic = "empty"
    if semantic == "reference":
        require(targets, "missing_target")
        extra["required"] = column in ("IDDOC", "OBJID")
    return dict(role="system", type=physical, size=col["size"], precision=0,
                semantic=semantic, targets=targets, **extra)


def _structure(tree, tables):
    sections = set(_CLASSES) | {"MainDataContDef", "TaskItem", md.GENERAL, "CRC", *_EXCLUDE_ONLY}
    require(all(isinstance(s, list) and s and s[0] in sections for s in tree)
            and len({s[0] for s in tree}) == len(tree), "md_section")
    header = md._section(tree, "MainDataContDef")
    task = md._section(tree, "TaskItem")
    crc = md._section(tree, "CRC")
    require(crc is None or (len(crc) == 2 and isinstance(crc[1], str) and crc[1].isascii()
                            and crc[1].isdigit()), "md_container")
    require(task and len(task) == 2 and isinstance(task[1], list)
            and len(task[1]) >= 3 and all(isinstance(s, str) for s in task[1]), "md_container")
    require(header and len(header) == 4 and header[2] in ("10011", "10009") and header[3] == "7120"
            and task[1][1] == "Торговля+Склад, редакция 9.2"
            and re.fullmatch(r"7\.70\.[0-9]+", task[1][2]), "md_version")
    limit = _integer(header[1])
    objects, names, ids, records = {}, {}, set(), {}
    fields, links, expected, owners = {}, {}, {}, {}

    def reserve(number):
        require(0 < number < limit and number not in ids, "duplicate_id")
        ids.add(number)

    def table(name, role, owner):
        require(name in tables and name not in expected, "missing_table")
        expected[name] = {}
        owners[name] = owner
        entry = tables[name]
        entry.update(role=role, object=owner)
        desc = entry["description"]
        if desc:
            require(desc[0].casefold() == objects[owner]["name"].casefold(), "dd_object")
        if len(desc) == 3:
            obj = objects[owner]
            require("number" in obj and desc[1:] == [obj["code"], str(obj["number"])], "dd_object")

    def add_field(key, owner, column, **field):
        require(key not in fields, "duplicate_field")
        fields[key] = dict(object=owner, column=column, **field)
        if field["targets"]:
            links[key] = field["targets"]

    task_number = _integer(task[1][0])
    reserve(task_number)
    for section in _EXCLUDE_ONLY:
        rows = md._section(tree, section)
        for (number, name), row in zip(md._records(rows, section), (rows or [])[1:]):
            reserve(number)
            require(all(isinstance(s, str) or s == ["Form"] for s in row[2:])
                    and row.count(["Form"]) <= 1, "md_container")
            objects[f"{section}:{number}"] = dict(code=section, number=number, name=name,
                                                  exclude_only=True, options=row[4:])
    for section, code in _CLASSES.items():
        rows = md._section(tree, section)
        for (number, name), row in zip(md._records(rows, section), (rows or [])[1:]):
            reserve(number)
            key = code + str(number)
            objects[key] = dict(code=code, number=number, name=name)
            records[key] = row
            names[code, number] = name
    require(records, "empty_md")
    for system in ("1SJOURN", "1SUSERS"):
        objects[system] = dict(code="system", name=system)
        table(system, system, system)
    values = []
    common = (md._section(tree, md.GENERAL) or [])[1:]
    common_names = set()

    def bind(owner, part, row, destinations):
        field = _attribute(row, part, names)
        reserve(field["number"])
        if part == "Params" and len(row) > 8:
            require(row[8] in ("0", "1"), "md_periodic")
            if row[8] == "1":
                field["role"] = "periodic"
                destinations = []
        if not destinations:
            values.append((owner, field))
        for dest in destinations:
            expected[dest]["SP" + row[0]] = field

    for item in common:
        bind("1SJOURN", md.GENERAL, item, ["1SJOURN"])
        require(item[1].casefold() not in common_names, "duplicate_attribute")
        common_names.add(item[1].casefold())
    for key, row in records.items():
        obj = objects[key]
        code, suffix = key[0], key[1:]
        if code == "C":
            values.append((key, _attribute(row, "constant", names)))
            continue
        if code == "E":
            enum = md._section(row, "EnumVal")
            require(all(not isinstance(s, list) or s is enum for s in row[2:]), "md_container")
            obj["values"] = {}
            # Canonical JSON sorts object keys, but EnumVal order is part of the schema.
            obj["value_order"] = []
            for (number, name), item in zip(md._records(enum, "EnumVal"), (enum or [])[1:]):
                require(all(isinstance(s, str) for s in item), "md_container")
                reserve(number)
                obj["values"][str(number)] = name
                obj["value_order"].append(number)
            require(obj["values"], "empty_enum")
            continue
        obj["options"] = [s for s in row[4:] if isinstance(s, str)]
        if code == "B":
            parent = _integer(row[md.CATALOG_OWNER])
            require(not parent or (("B", parent) in names and parent != obj["number"]), "catalog_owner")
            obj["owner"] = f"B{parent}" if parent else None
            levels = row[md.CATALOG_LEVELS] if len(row) > md.CATALOG_LEVELS else None
            obj["levels"] = _integer(levels) if isinstance(levels, str) else 0
            edit = row[md.CATALOG_EDIT] if len(row) > md.CATALOG_EDIT else None
            obj["edit"] = md.CATALOG_EDITS.get(edit) if isinstance(edit, str) else None
            table("SC" + suffix, "SC", key)
        elif code == "O":
            table("DH" + suffix, "DH", key)
            if len(md._section(row, "Table Fields") or []) > 1:
                table("DT" + suffix, "DT", key)
        else:
            require(row[4] in ("0", "1"), "register_mode")
            obj["mode"] = "balance" if row[4] == "0" else "turnover"
            table("RA" + suffix, "RA", key)
            if obj["mode"] == "balance":
                table("RG" + suffix, "RG", key)
        seen = common_names.copy() if code == "O" else set()
        parts = {"B": ("Params",), "O": ("Head Fields", "Table Fields"),
                 "R": ("Props", "Figures", "Flds")}[code]
        for sub in row[2:]:
            if not isinstance(sub, list) or (sub and sub[0] in parts):
                continue
            if sub == ["Form"] and "form" not in obj:
                obj["form"] = True
                continue
            # Only the empty numbered wrapper seen in the supported document layout.
            require(code == "O" and "refers_id" not in obj and len(sub) == 5
                    and isinstance(sub[0], str) and md.NUMBER.fullmatch(sub[0])
                    and sub[1:] == ["", "", "", ["Refers"]], "md_container")
            obj["refers_id"] = _integer(sub[0])
            reserve(obj["refers_id"])
        for part in parts:
            for item in (md._section(row, part) or [])[1:]:
                destinations = [_PARTS[part] + suffix]
                if part in ("Props", "Figures") and obj.get("mode") == "balance":
                    destinations.append("RG" + suffix)
                bind(key, part, item, destinations)
                require(item[1].casefold() not in seen, "duplicate_attribute")
                seen.add(item[1].casefold())

    if values:
        objects["1SCONST"] = dict(code="system", name="1SCONST")
        table("1SCONST", "1SCONST", "1SCONST")
        for owner, field in values:
            require(field["size"] <= tables["1SCONST"]["columns"].get("VALUE", {}).get("size", 0),
                    "constant_size")
            add_field(f"1SCONST.VALUE#{field['number']}", owner, "1SCONST.VALUE", **field)
    require(tables.keys() == expected.keys(), "unexpected_table")
    for name, entry in tables.items():
        role, owner = entry["role"], owners[name]
        columns = entry["columns"]
        mandatory, optional = _LAYOUT[role]
        required = set(mandatory.split()) | expected[name].keys()
        if role == "SC" and objects[owner]["owner"]:
            required.add("PARENTEXT")
        if role == "SC" and objects[owner]["levels"] > 1:
            required.add("PARENTID")
        require(required <= columns.keys() <= required | set(optional.split()), "column_set")
        for column, col in columns.items():
            field = expected[name].get(column)
            if field:
                require((col["type"], col["size"], col["precision"]) ==
                        (field["type"], field["size"], field["precision"])
                        and col["label"].casefold() == field["name"].casefold(), "md_dd_field")
                binding = [field["role"], field["code"], str(field["kind"])]
            else:
                field = _system_field(role, owner, column, col, objects, values)
                binding = ["system", field["type"], "0"]
            require(not col["binding"] or col["binding"] == binding, "dd_binding")
            add_field(name + "." + column, owner, name + "." + column, **field)
    return dict(layout=header[2:], next_id=limit, task_number=task_number, release=task[1][2],
                objects=objects, tables=tables,
                fields=fields, dependencies=links)


def inventory(source):
    """Inspect a flat, owner-closed snapshot. Return its structure and a recheck."""
    root = local_path(source)
    before = _listing(root)
    files = before[1]

    def recheck():
        require(_listing(root) == before, "snapshot_changed")

    path, expected = files["1CV7.MD"]
    with opened(path, expected) as fd:
        payload = md._payload(_MainStream(fd, expected[2]))
        require(payload, "md_stream")
        tree = md._tree(payload)
    tables = _dictionary(small_file(*files["1CV7.DD"], 16 * 1024**2))
    result = _structure(tree, tables)
    skipped = {}
    for name in sorted(files):
        if name in ("1CV7.MD", "1CV7.DD"):
            continue
        stem, extension = name.split(".")
        if name in ("1CV7.ORD", "ORDNOCHK.PRM"):
            skipped[name] = "sorting"
        else:
            require(stem in tables, "orphan_file")
            if extension != "DBF":
                skipped[name] = "index" if extension == "CDX" else "memo"
    require(all(name + ".DBF" in files for name in tables), "missing_dbf")
    for name in sorted(tables, key=lambda n: (n not in ("1SUSERS", "1SJOURN"), n)):
        tables[name].update(_dbf(*files[name + ".DBF"], tables[name]["columns"]))
    recheck()
    result.update(files=sorted(files), skipped=skipped)
    result["schema"] = fingerprint(result)
    return result, recheck
