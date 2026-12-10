"""External print forms registered by the 7.7 accounting configuration in ExtForms/PrnForms."""

import argparse
from dataclasses import dataclass, field
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import re
import struct
import sys
import tempfile

from .artifacts import _container, _publish, sha256
from .ert_module import ErtError, decompress_module
from .metadata77 import Metadata


IDENT = r"[^\W\d]\w*"
OBJECT = re.compile(rf'"({IDENT}\.{IDENT})"')


def _label(value, field):
    if not isinstance(value, str) or not value.strip() or value.splitlines() != [value] or "\0" in value:
        raise ValueError(f"{field}: нужна непустая строка без перевода строки и NUL")
    value.encode("cp1251")
    return value


@dataclass(frozen=True)
class PrintForm:
    path: Path
    data: bytes = field(repr=False)
    documents: tuple[str, ...]
    title: str | None
    button: str | None

    @classmethod
    def load(cls, source, documents, title=None, button=None):
        source = Path(source)
        reserved = ntpath.isreserved(source.name) if hasattr(ntpath, "isreserved") else PureWindowsPath(source.name).is_reserved()
        if (source.suffix.casefold() != ".ert" or PureWindowsPath(source.name).name != source.name
                or re.search(r'[<>:"|?*\x00-\x1f]', source.name) or reserved):
            raise ValueError("Нужен файл .ert с допустимым именем Windows")
        source.name.encode("cp1251")
        if not isinstance(documents, (list, tuple)) or not documents or not all(
                isinstance(d, str) and re.fullmatch(rf"Документ\.{IDENT}", d, re.I) for d in documents):
            raise ValueError("documents: нужен список видов Документ.<Имя>")
        if title is not None:
            _label(title, "title")
        if button is not None:
            _label(button, "button")
        data = source.read_bytes()
        try:
            cfb, module, _ = _container(data)
            decompress_module(cfb.read_stream(module)).decode("cp1251")
        except (ErtError, ValueError, IndexError, struct.error) as error:
            raise ValueError(f"{source.name}: не удалось прочитать ERT: {error}") from error
        return cls(source.absolute(), data, tuple(documents), title, button)

    def public(self):
        return dict(file=self.path.name, sha256=sha256(self.data), documents=list(self.documents),
                    title=self.title, button=self.button)


@dataclass(frozen=True)
class Descriptor:
    objects: tuple[str, ...]
    title: str
    button: str

    @classmethod
    def read(cls, raw):
        rows = raw.decode("cp1251").splitlines()
        if len(rows) != 3 or not all(row.startswith(key) for row, key in
                                     zip(rows, ("Объект=", "Название=", "Кнопка="))):
            raise ValueError("Ожидаются три строки EFD: Объект, Название, Кнопка")
        objects = []
        for token in rows[0].partition("=")[2].split(","):
            match = OBJECT.fullmatch(token.strip())
            if not match:
                raise ValueError(f"Неверный адрес объекта в EFD: {token!r}")
            objects.append(match[1])
        return cls(tuple(objects), rows[1].partition("=")[2], rows[2].partition("=")[2])

    def encode(self):
        objects = ", ".join(f'"{obj}"' for obj in self.objects)
        return f"Объект={objects}\r\nНазвание={self.title}\r\nКнопка={self.button}".encode("cp1251")


def _child(parent, name):
    """Use Windows' case-insensitive filenames on all hosts. Keep writes in the registry directory."""
    matches = [p for p in parent.iterdir() if p.name.casefold() == name.casefold()] if parent.is_dir() else []
    if len(matches) > 1:
        raise ValueError(f"Неоднозначное имя файла: {name}")
    path = matches[0] if matches else parent / name
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Ссылка вместо ожидаемого пути: {path}")
    return path


def _paths(base):
    base = Path(base).resolve(strict=True)
    md = _child(base, "1Cv7.MD")
    if not md.is_file():
        raise ValueError(f"В каталоге базы нет 1Cv7.MD: {base}")
    return md, _child(_child(base, "ExtForms"), "PrnForms")


def registrations(base, document=None):
    _, folder = _paths(base)
    if not folder.exists():
        return []
    forms = []
    for path in sorted(folder.iterdir(), key=lambda p: p.name.casefold()):
        if path.suffix.casefold() != ".efd":
            continue
        try:
            desc = Descriptor.read(_child(folder, path.name).read_bytes())
        except (ValueError, OSError) as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
        if document and document.casefold() not in {o.casefold() for o in desc.objects}:
            continue
        ert = _child(folder, path.stem + ".ert")
        forms.append(dict(ert=ert.name, efd=path.name, objects=list(desc.objects), title=desc.title,
                          button=desc.button, available=ert.is_file()))
    return forms


def _write_descriptor(path, raw, original):
    if original is None:
        _publish(path, raw, Descriptor.read, [])
        return
    staging = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".harness77-", delete=False) as stream:
            staging = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if staging.read_bytes() != raw or path.read_bytes() != original:
            raise ValueError(f"{path.name}: файлы изменились во время регистрации")
        os.replace(staging, path)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)


def register(base, form):
    from .basecopy77 import _lock_updates

    md, folder = _paths(base)
    try:
        metadata = Metadata(md.read_bytes())
    except (ErtError, ValueError, IndexError, struct.error) as error:
        raise ValueError(f"{md.name}: не удалось прочитать метаданные: {error}") from error
    documents = []
    for address in form.documents:
        number = metadata.number("O", address.split(".", 1)[1])
        if number is None:
            raise ValueError(f"В метаданных базы нет {address}")
        documents.append("Документ." + metadata.names["O", number])
    folder.mkdir(parents=True, exist_ok=True)
    guard = ".harness77-print-forms"
    _child(folder, guard + ".guard")
    with _lock_updates(folder / guard, wait=True):
        ert = _child(folder, form.path.name)
        efd = _child(folder, ert.stem + ".efd")
        original = efd.read_bytes() if efd.exists() else None
        previous = Descriptor.read(original) if original is not None else None
        objects = list(previous.objects) if previous else []
        for document in documents:
            if document not in objects:
                objects.append(document)
        desc = Descriptor(tuple(objects), form.title if form.title is not None else
                          (previous.title if previous else ert.stem),
                          form.button if form.button is not None else (previous.button if previous else "Печать"))
        added = not ert.exists()
        if not added and ert.read_bytes() != form.data:
            raise ValueError(f"{ert.name}: одноимённая ERT уже установлена с другим содержимым")
        raw = original if previous == desc else desc.encode()
        if added:
            _publish(ert, form.data, lambda data: None, [])
        # The configuration discovers registrations by EFD. Publishing it last also makes a
        # retry after interruption between the two files safe with the identical ERT.
        if raw != original:
            try:
                _write_descriptor(efd, raw, original)
            except (ValueError, OSError, ErtError):
                if added and (efd.read_bytes() if efd.exists() else None) == original and ert.read_bytes() == form.data:
                    ert.unlink()
                raise
        return dict(ert=ert.name, ert_sha256=sha256(form.data), efd=efd.name, efd_sha256=sha256(raw),
                    objects=objects, title=desc.title, button=desc.button, changed=added or raw != original)


def profile_forms(rows, directory):
    if not isinstance(rows, list):
        raise ValueError("configuration.print_forms должен быть массивом таблиц")
    forms = []
    for row in rows:
        if (not isinstance(row, dict) or row.keys() - {"ert", "documents", "title", "button"}
                or not isinstance(row.get("ert"), str) or not row["ert"]):
            raise ValueError("print_forms: нужны ert и documents, допустимы title и button")
        forms.append(PrintForm.load(directory / row["ert"], row.get("documents"), row.get("title"), row.get("button")))
    return tuple(forms)


def main(argv=None):
    from . import print_layout77
    parser = argparse.ArgumentParser(prog="harness77 print-form", description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="Прочитать регистрации ExtForms/PrnForms")
    listing.add_argument("--base", type=Path, required=True)
    listing.add_argument("--document", help="Отобрать регистрации по адресу документа")
    install = commands.add_parser("register", help="Зарегистрировать внешнюю ERT для документа")
    install.add_argument("--base", type=Path, required=True)
    install.add_argument("--ert", type=Path, required=True)
    install.add_argument("--document", action="append", required=True, help="Документ.<Имя>, можно повторить")
    install.add_argument("--title", help="Название в списке печатных форм")
    install.add_argument("--button", help="Заголовок кнопки после выбора формы")
    print_layout77.add_commands(commands)
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            result = registrations(args.base, args.document)
        elif args.command == "register":
            result = register(args.base, PrintForm.load(args.ert, args.document, args.title, args.button))
        else:
            result = print_layout77.run(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return int(args.command == "check" and not result["passed"])
    except (OSError, ValueError, ErtError, struct.error) as error:
        print(f"print-form: {error}", file=sys.stderr)
        return 2
