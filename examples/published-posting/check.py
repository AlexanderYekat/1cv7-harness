"""Read-only posting check for the DBF schema of the public 1C 7.7 demo «Задача»."""

from argparse import ArgumentParser
from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from struct import unpack_from
import sys


REVISION = "7192503ed85cf59fbd2ad45d7fce56ce7d41b506"
PUBLISHED_HASHES = {
    "1Cv7.MD": "5ea2aeef230db693bda919372be47f8b4ec0ab06daa1b630c7b7a8f616c72d46",
    "1Cv7.DD": "24b5dc2b0f35a6f12742bbe6cdc9b622e312b2a04558da7af16fed36a22f400a",
    "1SJOURN.DBF": "aae1c1b7ce2e074d64fc3f4fcf8ff0887f71820d1519b49d9e9cb4f748b3014e",
    "DT36.DBF": "18004e4edc2c5493c26a350f827a8d665a6f4c3348f431db8049da14057b4db7",
    "RA40.DBF": "457ffe8c0077f2cafcc9527d1fb79886f4b6a98b170b5b334a03e74ac57a5226",
    "RG40.DBF": "b8573da3a2c52bc4b749f605755947637b4b2cbaf3c446afc531457f9edc24dc",
    "SC12.DBF": "e09ed9c34fe3553d14d25115615a8c48a61053a31b80dd176ef8bed3efc6fac4",
}

TABLES = {
    "1SJOURN": ("Журналы", "IDDOC IDDOCDEF DATE DOCNO CLOSED ISMARK ACTCNT RF40"),
    "DT36": ("Документ (Мн.ч.) Тестовый1", "IDDOC LINENO SP38 SP43"),
    "RA40": ("Регистр (Дв.) Товары", "IDDOC LINENO ACTNO DEBKRED SP41 SP42"),
    "RG40": ("Регистр Товары", "PERIOD SP41 SP42"),
    "SC12": ("Справочник Номенклатура", "ID CODE DESCR"),
}

BUSINESS_COLUMNS = {
    "DT36": {"SP38": ("(P)Товар", ("C", 9, 0)), "SP43": ("(P)Количество", ("N", 11, 0))},
    "RA40": {"SP41": ("(P)Товар", ("C", 9, 0)), "SP42": ("(P)Количество", ("N", 11, 0))},
    "RG40": {"SP41": ("(P)Товар", ("C", 9, 0)), "SP42": ("(P)Количество", ("N", 11, 0))},
}


def read_dictionary(data: bytes) -> dict:
    tables = {}
    fields = None
    for line in data.decode("cp1251").splitlines():
        if line.startswith("T="):
            table, description, *_ = (part.strip() for part in line[2:].split("|"))
            if table in tables:
                raise ValueError(f"duplicate DD table {table!r}")
            fields = {}
            tables[table] = description, fields
        elif line.startswith("F="):
            field, label, kind, size, decimals = (part.strip() for part in line[2:].split("|"))
            if fields is None or field in fields:
                raise ValueError(f"misplaced or duplicate DD field {field!r}")
            fields[field] = label, (kind, int(size), int(decimals))
    return tables


def read_dbf(table: str, data: bytes, columns: dict) -> tuple[list, dict]:
    if len(data) < 33 or data[0] != 3:
        raise ValueError(f"{table}: expected DBF version 3")
    count, header_size, record_size = unpack_from("<IHH", data, 4)
    if (
        header_size < 33 or (header_size - 33) % 32
        or header_size + count * record_size > len(data)
        or data[header_size - 1] != 0x0D
    ):
        raise ValueError(f"{table}: invalid DBF header or truncated records")

    offset = 1
    selected = {}
    for index in range(32, header_size - 1, 32):
        name = data[index:index + 11].rstrip(b"\0").decode("ascii")
        kind = chr(data[index + 11])
        size, decimals = data[index + 16:index + 18]
        if name in columns:
            if (kind, size, decimals) != columns[name] or name in selected:
                raise ValueError(f"{table}.{name}: DBF descriptor disagrees with DD")
            selected[name] = kind, slice(offset, offset + size)
        offset += size
    if offset != record_size or selected.keys() != columns.keys():
        raise ValueError(f"{table}: invalid DBF fields or record length")

    records = []
    deleted = 0
    for start in range(header_size, header_size + count * record_size, record_size):
        record = data[start:start + record_size]
        if record[0] == 0x2A:
            deleted += 1
            continue
        if record[0] != 0x20:
            raise ValueError(f"{table}: invalid DBF deletion flag at byte {start}")
        row = {}
        for name, (kind, field) in selected.items():
            value = record[field].decode("cp1251").strip()
            if kind == "N":
                value = int(value) if value else None
            elif kind == "D":
                value = date.fromisoformat(value).isoformat() if value else None
            row[name] = value
        records.append(row)
    return records, {"header_records": count, "active_records": len(records), "deleted_records": deleted}


def group_by_document(rows: list) -> dict:
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["IDDOC"]].append(row)
    return grouped


def movement_counts(counts: Counter) -> list:
    return [
        {"item_id": item, "quantity": quantity, "debkred": kind, "count": count}
        for (item, quantity, kind), count in counts.items()
    ]


def check(base: Path, published: bool, requested_ids: list[str], multiplier: int, report: dict) -> None:
    files = {name: (base / name).read_bytes() for name in PUBLISHED_HASHES}
    hashes = {name: sha256(data).hexdigest() for name, data in files.items()}
    public_match = hashes == PUBLISHED_HASHES
    report["source"] = {
        "kind": "published_snapshot" if public_match else "local_copy",
        "reference_revision": REVISION,
        "reference_path": "BIN/Plugins/v77",
        "matches_published_bytes": public_match,
        "sha256": hashes,
    }
    if published and not public_match:
        raise ValueError("input differs from the published snapshot: " + ", ".join(
            name for name, digest in hashes.items() if digest != PUBLISHED_HASHES[name]
        ))

    dictionary = read_dictionary(files["1Cv7.DD"])
    rows = {}
    report["tables"] = {}
    for table, (expected_label, names) in TABLES.items():
        label, fields = dictionary[table]
        if label != expected_label:
            raise ValueError(f"{table}: unexpected DD table description {label!r}")
        for name, expected in BUSINESS_COLUMNS.get(table, {}).items():
            if fields[name] != expected:
                raise ValueError(f"{table}.{name}: unexpected DD business field description or type")
        columns = {name: fields[name][1] for name in names.split()}
        rows[table], stats = read_dbf(table, files[table + ".DBF"], columns)
        report["tables"][table] = {"description": label, **stats}

    journal = group_by_document(rows["1SJOURN"])
    targets = {
        row["IDDOC"]: row for row in rows["1SJOURN"]
        if int(row["IDDOCDEF"], 36) == 36
    }
    selected = requested_ids or [doc_id for doc_id, row in targets.items() if row["CLOSED"] & 1]
    details = group_by_document(rows["DT36"])
    movements = group_by_document(rows["RA40"])
    items = {row["ID"]: row for row in rows["SC12"]}
    violations = report["violations"]
    report["selection"] = {
        "document_type": 36, "journal_documents_of_type": len(targets),
        "requested_document_ids": requested_ids, "selected_document_ids": selected,
    }
    report["documents"] = []
    if not selected:
        violations.append({"code": "no_documents_selected"})

    for doc_id in selected:
        before = len(violations)
        document = targets.get(doc_id)
        if document is None or len(journal[doc_id]) != 1:
            violations.append({"code": "document_missing_or_ambiguous", "document_id": doc_id})
            continue
        posted = bool(document["CLOSED"] & 1)
        marked = document["ISMARK"] == "*"
        if not posted or marked:
            violations.append({"code": "document_not_active_and_posted", "document_id": doc_id})
        if document["RF40"] != 1:
            violations.append({"code": "register_flag_missing", "document_id": doc_id})
        if not details[doc_id]:
            violations.append({"code": "document_has_no_rows", "document_id": doc_id})
        expected = Counter((row["SP38"], row["SP43"] * multiplier, 0) for row in details[doc_id])
        observed = Counter((row["SP41"], row["SP42"], row["DEBKRED"]) for row in movements[doc_id])
        missing_items = sorted({key[0] for key in expected.keys() | observed.keys()} - items.keys())
        if missing_items:
            violations.append({"code": "item_missing", "document_id": doc_id, "item_ids": missing_items})
        if expected != observed:
            violations.append({
                "code": "movements_mismatch", "document_id": doc_id,
                "missing": movement_counts(expected - observed),
                "unexpected": movement_counts(observed - expected),
            })

        report["documents"].append({
            "status": "passed" if len(violations) == before else "failed",
            "document_id": doc_id, "number": document["DOCNO"], "date": document["DATE"],
            "posted": posted, "marked_for_deletion": marked, "closed_raw": document["CLOSED"],
            "register_flag": document["RF40"], "action_counter_raw": document["ACTCNT"],
            "rows": [{"line": r["LINENO"], "item_id": r["SP38"], "quantity": r["SP43"]}
                     for r in details[doc_id]],
            "movements": [
                {"line": r["LINENO"], "action": r["ACTNO"], "debkred": r["DEBKRED"],
                 "direction": "receipt" if r["DEBKRED"] == 0 else "other",
                 "item_id": r["SP41"], "quantity": r["SP42"]}
                for r in movements[doc_id]
            ],
        })

    report["items"] = {key: {"code": row["CODE"], "name": row["DESCR"]} for key, row in items.items()}
    totals = [{"period": r["PERIOD"], "item_id": r["SP41"], "quantity": r["SP42"]} for r in rows["RG40"]]
    totals_report = {"status": "observed", "rows": totals}
    if public_match:
        # All five movements in this snapshot are receipts on one day for one item.
        # Each stored period has the same balance. Adding the two balances would double-count it.
        receipt_sums = Counter()
        for row in rows["RA40"]:
            receipt_sums[row["SP41"]] += row["SP42"]
        totals_match = (
            all(r["DEBKRED"] == 0 for r in rows["RA40"])
            and receipt_sums.keys() == {t["item_id"] for t in totals}
            and all(t["quantity"] == receipt_sums[t["item_id"]] for t in totals)
        )
        totals_report.update(status="passed" if totals_match else "failed", receipt_sums=receipt_sums)
        if not totals_match:
            violations.append({"code": "register_totals_mismatch"})
    report["register_totals"] = totals_report


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="directory containing a closed demo DBF snapshot")
    parser.add_argument("--published", action="store_true", help="require the public snapshot hashes")
    parser.add_argument("--document-id", action="append", default=[], help="journal ID to check; repeat as needed")
    parser.add_argument("--expected-multiplier", type=int, default=1, help="scale expected quantities only")
    args = parser.parse_args()
    ids = list(dict.fromkeys(doc_id.strip() for doc_id in args.document_id))
    if args.expected_multiplier < 1 or "" in ids:
        parser.error("use a positive expected multiplier and nonempty document IDs")

    report = {
        "schema_version": 1,
        "scope": "stored_dbf_posting",
        "configuration": "Задача / Тестовый1 / Товары",
        "platform_checked": False,
        "expected_multiplier": args.expected_multiplier,
        "violations": [],
    }
    try:
        check(args.base, args.published, ids, args.expected_multiplier, report)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        report.update(status="error", error=str(exc))
        exit_code = 2
    else:
        exit_code = int(bool(report["violations"]))
        report["status"] = "failed" if exit_code else "passed"
    report["exit_code"] = exit_code
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
