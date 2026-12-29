"""Qualification and one-shot upgrade of an explicitly pinned external DBF test base."""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import uuid

from . import basecopy77 as copy, md77, schema77
from .doctor77 import pe_machine
from .ert_module import ErtError
from .metadata77 import load, _section
from .report77 import sha256_file

EXE_SHA = "562790a34f8491782886e91e36a0800b8fd359afe91bfcf6f575ee4cb181f9bf"
CONFIGURATION = "Торговля+Склад, редакция 9.2"
SUFFIXES = {".dbf", ".cdx", ".fpt", ".dbt"}
NAMES = {"1cv7.md", "1cv7.dd", "1cv7.ord", "ordnochk.prm"}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _regular(path):
    info = path.lstat()
    require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and not path.is_symlink(), f"ссылка вместо файла или каталога {path.name}")


def selected_files(base):
    """Do not bring in add-ins, user startup files, executable code or cash-register drivers."""
    for path in base.iterdir():
        if path.name.lower() in NAMES or path.suffix.lower() in SUFFIXES:
            _regular(path)
            require(path.is_file(), f"требуется файл {path.name}")
            yield path
    users = base / "UsrDef"
    if users.exists():
        _regular(users)
        for path in users.glob("*.usr"):
            _regular(path)
            require(path.is_file(), "ошибка файла пользователей")
            yield path


def _inventory(base):
    locked = copy.open_in_1c(base)
    require(not locked, f"база занята ({locked})")
    require(not os.path.lexists(base / copy.MARKER), "источник уже является копией harness77")
    return {path.relative_to(base).as_posix(): sha256_file(path) for path in selected_files(base)}


def _dbf(path):
    """Read dBASE III field descriptors. Reject truncated headers and incomplete records."""
    with path.open("rb") as stream:
        header = stream.read(32)
        require(len(header) == 32 and header[0] == 3, f"{path.name}: требуется DBF III")
        count, offset, width = struct.unpack_from("<IHH", header, 4)
        require(offset >= 65 and (offset - 33) % 32 == 0 and width > 1 and
                path.stat().st_size in (offset + count * width, offset + count * width + 1),
                f"{path.name}: неверная длина таблицы")
        fields = {}
        pos = 1
        for _ in range((offset - 33) // 32):
            raw = stream.read(32)
            name = raw[:11].partition(b"\0")[0].decode("ascii").upper()
            require(name and name not in fields and raw[16], f"{path.name}: неверное описание поля")
            fields[name] = (pos, raw[16], chr(raw[11]), raw[17])
            pos += raw[16]
        require(pos == width and stream.read(1) == b"\r", f"{path.name}: неверный заголовок")
    return count, offset, width, fields


def snapshot(path, *, additional=None):
    """Compare all original field bytes and deletion marks, including duplicate records."""
    count, offset, width, fields = _dbf(path)
    if additional:
        require(additional in fields, f"{path.name}: нет нового поля {additional}")
        start, length, kind, precision = fields.pop(additional)
        require((length, kind, precision) == (9, "C", 0), "неверный тип поля перечисления в DBF")
    ordered = sorted(fields.items())
    columns = [slice(pos, pos + size) for _, (pos, size, _, _) in ordered]
    digests = Counter()
    with path.open("rb") as stream:
        stream.seek(offset)
        for _ in range(count):
            row = stream.read(width)
            require(len(row) == width, f"{path.name}: таблица оборвана")
            if additional:
                require(row[start:start + length].strip() in (b"", b"0"), "у прежнего товара заполнена группа")
            digests[hashlib.sha256(row[:1] + b"".join(row[col] for col in columns)).digest()] += 1
    digest = hashlib.sha256()
    for key, n in sorted(digests.items()):
        digest.update(key + n.to_bytes(4, "little"))
    return {"records": count, "fields": {k: v[1:] for k, v in ordered}, "data_sha256": digest.hexdigest()}


def _tables(metadata):
    catalog = metadata.number("B", "Номенклатура")
    document = metadata.number("O", "ЧекККМ")
    require(catalog and document, "нет Номенклатуры или ЧекККМ")
    attrs = metadata.attributes("Документ", "ЧекККМ")
    mark = attrs.get("маркаbase64")
    require(mark and mark.part == "Table Fields" and mark.code == "S" and mark.length,
            "нет строкового реквизита МаркаBase64 в ЧекККМ")
    doc = next(row for row in metadata._section("Documents")[1:] if int(row[0]) == document)
    number = next(row[0] for row in _section(doc, mark.part)[1:] if row[1] == mark.name)
    return (f"SC{catalog}", "1SJOURN", f"DH{document}", f"DT{document}"), f"SP{number}", mark.length


def _dictionary(dd):
    require("D=DDV7120|" in dd, "неподдерживаемый словарь данных")
    tables = {}
    for table in re.split(r"^T=", dd, flags=re.M)[1:]:
        name = table.partition("|")[0].strip().upper()
        require(re.fullmatch("[A-Z0-9_]+", name) and name not in tables, "неизвестная или повторная таблица DD")
        tables[name] = table
    return tables


def _dd_field(table, name, size):
    fields = [line.split("|") for line in table.splitlines()
              if line.startswith("F=") and line.partition("|")[0][2:].strip() == name]
    return len(fields) == 1 and [s.strip() for s in fields[0][2:5]] == ["C", str(size), "0"]


def qualify(report, base, exe, md_sha256, dd_sha256):
    require(base.is_dir() and exe.is_file(), "нужны каталог файловой базы и файл платформы")
    hashes = report["sha256"] = {}
    for name, path in (("exe", exe), ("1Cv7.MD", base / "1Cv7.MD"), ("1Cv7.DD", base / "1Cv7.DD")):
        _regular(path)
        hashes[name] = sha256_file(path)
    report["platform_version"] = "7.70.027" if hashes["exe"] == EXE_SHA else None
    report["components"] = {"required": ["1cv7l.exe x86", "DBF"], "excluded": ["ExtForms", "*.dll", "*.ocx"]}
    metadata = load(base / "1Cv7.MD")
    report["configuration"] = metadata.configuration
    require(hashes["exe"] == EXE_SHA and pe_machine(exe) == 0x14C, "платформа не соответствует 7.70.027 x86")
    require(metadata.configuration == CONFIGURATION, "поддерживается только ТиС 9.2")
    task = metadata._section("TaskItem")[1]
    require(len(task) > 2 and isinstance(task[2], str) and task[2], "нет версии конфигурации")
    report["release"] = task[2]
    require(md_sha256 and dd_sha256, "нужно явное подтверждение обоих SHA-256 источника (MD и DD)")
    require((hashes["1Cv7.MD"], hashes["1Cv7.DD"]) == (md_sha256.lower(), dd_sha256.lower()),
            "SHA-256 MD или DD не соответствует разрешённому источнику")
    inventory = _inventory(base)
    tables, mark, size = _tables(metadata)
    dd = (base / "1Cv7.DD").read_text("cp1251")
    dictionary = _dictionary(dd)
    actual = {name.casefold(): digest for name, digest in inventory.items()}
    for name in dictionary:
        require(name.casefold() + ".dbf" in actual, f"отсутствует таблица {name} из DD")
    for name in inventory:
        path = Path(name)
        if path.suffix.lower() in SUFFIXES:
            require(path.stem.upper() in dictionary or re.fullmatch(r"T[0-9]+", path.stem.upper()),
                    f"незнакомый файл таблицы {name}")
    records = report["tables"] = {}
    for name in ("1SUSERS", *tables):
        file = name + ".DBF"
        require(name in dictionary, f"в DD нет {name}")
        count, _, _, fields = _dbf(base / file)
        hashes[file] = sha256_file(base / file)
        records[name] = count
        if name == tables[-1]:
            require(fields.get(mark, ())[1:3] == (size, "C") and
                    _dd_field(dictionary[name], mark, size), "привязка МаркаBase64 не совпала с DD/DBF")
    require(all(n > 0 for n in (records[tables[0]], records[tables[2]], records[tables[3]])),
            "для проверки сохранности нужны существующие товары и чеки")
    require(metadata.sha256 == hashes["1Cv7.MD"] and
            all(actual.get(name.casefold()) == digest for name, digest in hashes.items() if name != "exe"),
            "исходные файлы изменились во время проверки")
    report["input_files"] = len(inventory)
    report["source_sort_option"] = "OrdNoChk.prm" if "ordnochk.prm" in actual else None
    report["inventory_sha256"] = hashlib.sha256(json.dumps(sorted(inventory.items())).encode()).hexdigest()
    return inventory, tables


def _fresh(source, dest, inventory, rid):
    dest.mkdir()
    with (dest / copy.MARKER).open("x", encoding="utf-8") as stream:
        json.dump({"run_id": rid, "complete": False}, stream)
    for relative, digest in inventory.items():
        target = dest / relative
        target.parent.mkdir(exist_ok=True)
        _regular(source / relative)
        with (source / relative).open("rb") as reader, target.open("xb") as writer:
            shutil.copyfileobj(reader, writer, 1024 * 1024)
        require(sha256_file(target) == digest, f"файл копии не совпал с исходным {relative}")
    require(_inventory(source) == inventory, "база изменилась при копировании")
    (dest / copy.MARKER).write_text(json.dumps({"run_id": rid, "complete": True}), "utf-8")


def _data(base, tables, group=None):
    return {name: snapshot(base / (name + ".DBF"), additional=group if name == tables[0] else None)
            for name in tables}


def _project(base, modules, candidate):
    draft = md77.build(base / "1Cv7.MD", modules, None)
    plan = draft.get("plan")
    # The qualified upgrade checks the full marking change, not arbitrary file-only operations.
    require(plan and plan["requires_reorganization"] and {"enumeration", "attribute", "browser"} <= plan.keys()
            and plan["attribute"]["type_source"] == "enumeration",
            "tis-upgrade требует полный проект schema77.json с новым перечислением, реквизитом этого типа и колонкой")
    require(plan["attribute"]["catalog"] == "Номенклатура" and plan["browser"]["document"] == "ЧекККМ"
            and plan["browser"]["preserve"] == "МаркаBase64", "проект не относится к ТиС")
    require(sha256_file(candidate) == draft["output"]["sha256"], "MD не совпадает с проверенным планом сборки")
    schema77.verify(load(candidate), plan)
    return draft


def _check_result(dest, tables, plan, before):
    actual = load(dest / "1Cv7.MD")
    schema77.verify(actual, plan)
    group = "SP" + str(plan["attribute"]["id"])
    dd = (dest / "1Cv7.DD").read_text("cp1251")
    require(_dd_field(_dictionary(dd).get(tables[0], ""), group, 9), f"в словаре копии нет {group} типа C(9)")
    after = _data(dest, tables, group)
    for name in tables:
        require(after[name] == before[name], f"изменились прежние поля или записи {name}")
    return {"installed_md_sha256": actual.sha256, "installed_dd_sha256": sha256_file(dest / "1Cv7.DD"),
            "new_field": group, "old_groups_empty": True,
            "unchanged": {name: {"records": data["records"], "sha256": data["data_sha256"]}
                          for name, data in after.items()}}


def execute(*, base, exe, md_sha256=None, dd_sha256=None, copy_path=None, modules=None, candidate=None,
            user=None, accept_reorganization=False, exercise=False, driver=None):
    upgrade = modules is not None
    report = {"schema_version": 1, "tool": "harness77", "operation": "tis-upgrade" if upgrade else "tis-check",
              "status": "blocked", "platform_checked": False, "stage": "files", "files_checked": False,
              "loaded": False, "reorganized": False, "enterprise_checked": False, "scenarios": {},
              "mode": "offline" if exercise else "configurator", "cleanup": None}
    locked = False
    original = None
    rid = str(uuid.uuid4())
    try:
        base, exe = Path(base).resolve(strict=True), Path(exe).resolve(strict=True)
        inventory, tables = qualify(report, base, exe, md_sha256, dd_sha256)
        report["files_checked"] = True
        if upgrade or copy_path is not None:
            report["stage"] = "copy_path"
            base, dest = copy.copy_paths(base, copy_path)
            require(not os.path.lexists(dest), "путь копии уже занят, прежняя копия не используется")
            require(not os.path.lexists(copy.lock_path(dest)), "существует замок пути копии")
            if driver is None:
                require(os.name == "nt", "проверка регистрации и запуск 1С требуют Windows")
                from . import tis_windows77 as driver
            require(driver.registered(dest), "путь копии не зарегистрирован в 1С")
        if upgrade:
            report["stage"] = "plan"
            original = copy.listing(base)
            candidate = Path(candidate).resolve(strict=True)
            require(candidate.is_file() and not candidate.is_relative_to(base), "нужен отдельный файл сборки MD")
            require(user and not any(ord(c) < 32 or c in '/"' for c in user), "требуется имя пользователя 1С")
            draft = _project(base, modules, candidate)
            plan = report["plan"] = draft["plan"]
            report["candidate_sha256"] = draft["output"]["sha256"]
            if exercise:
                from .tis_offline77 import reviewed
                reviewed(candidate.read_bytes())
            report["stage"] = "copy"
            copy.acquire(dest, rid)
            locked = True
            _fresh(base, dest, inventory, rid)
            require(copy.unchanged(base, original)["unchanged"], "база изменилась до запуска")
            before = _data(base, tables)
            require(sha256_file(exe) == EXE_SHA, "файл платформы изменился")
            require(sha256_file(candidate) == report["candidate_sha256"], "сборка изменилась до запуска")
            report["stage"] = "load"
            driver.configure(exe, dest, user, candidate, report, accept_reorganization)
            require(report["loaded"] and accept_reorganization and report["reorganized"],
                    "Конфигуратор не подтвердил реорганизацию")
            report["stage"] = "compare"
            report["comparison"] = _check_result(dest, tables, plan, before)
            if exercise:
                report["stage"] = "enterprise"
                driver.exercise(exe, dest, user, candidate, report)
                require(report["enterprise_checked"] and report["scenarios"] and
                        all(v["status"] == "passed" for v in report["scenarios"].values()),
                        "прикладные проверки не завершены")
        report.update(status="passed", stage="complete")
    except (OSError, ValueError, RuntimeError, ErtError, struct.error, IndexError, KeyError,
            StopIteration, subprocess.TimeoutExpired) as exc:
        report["reason"] = f"{type(exc).__name__}: {exc}"
    finally:
        if original is not None:
            issues = []
            if locked:
                try:
                    _regular(dest)
                    report["cleanup"] = copy.remove(dest, run_id=rid)
                    require(report["cleanup"]["removed"], report["cleanup"]["error"])
                except (OSError, ValueError, RuntimeError) as exc:
                    issues.append(f"очистка: {exc}")
                try:
                    require(copy.release(dest, rid), "не удалось снять замок")
                except (OSError, ValueError, RuntimeError) as exc:
                    issues.append(str(exc))
            try:
                report["source_unchanged"] = (_inventory(base) == inventory and
                                              copy.unchanged(base, original)["unchanged"])
                require(report["source_unchanged"], "источник изменён")
            except (OSError, ValueError, RuntimeError) as exc:
                issues.append(str(exc))
            if issues:
                if report["status"] == "passed":
                    report["stage"] = "cleanup"
                report.update(status="blocked", cleanup_errors=issues)
    return report


def main(command, argv):
    parser = argparse.ArgumentParser(prog="harness77 " + command, allow_abbrev=False)
    upgrade = command == "tis-upgrade"
    for name in ("base", "exe", "copy-path"):
        parser.add_argument("--" + name, type=Path, required=upgrade or name != "copy-path")
    for name in ("md-sha256", "dd-sha256"):
        parser.add_argument("--" + name, required=upgrade)
    if upgrade:
        parser.add_argument("--modules", type=Path, required=True)
        parser.add_argument("--candidate", type=Path, required=True)
        parser.add_argument("--user", required=True, help="Пользователь тестовой базы с пустым паролем")
        parser.add_argument("--accept-reorganization", action="store_true")
        parser.add_argument("--exercise", action="store_true")
    report = execute(**vars(parser.parse_args(argv)))
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["status"] == "passed" else 2
