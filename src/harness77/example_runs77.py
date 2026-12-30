"""Owner-side registration of a previously verified native ERT and its MD."""

from pathlib import Path

from . import project_status77, run_status77
from .history77 import hash_value
from .project_status77 import ConnectionBlocked


HASHES = {"md_sha256", "ert_sha256", "source_sha256", "protocol_sha256"}
MAX_RUNS = 256


def validate(records):
    if not isinstance(records, list) or len(records) > MAX_RUNS:
        raise ConnectionBlocked("examples_invalid")
    seen = set()
    for row in records:
        if (not isinstance(row, dict) or row.keys() != HASHES | {"run_id"}
                or not run_status77._valid_id(row["run_id"]) or row["run_id"] in seen
                or not all(hash_value(row[k]) for k in HASHES)):
            raise ConnectionBlocked("examples_invalid")
        seen.add(row["run_id"])
    return records


def _verified(folder):
    run_id = folder.name
    if not run_status77._valid_id(run_id):
        raise ValueError("Ожидается каталог запуска с номером run_id")
    if folder.parent.name == "runs" and folder.parent.parent.name == ".artifacts":
        status, report, protocol = run_status77.read_run(folder.parents[2], run_id)
    elif folder.parent.name == "results" and folder.parent.parent.name == ".harness77":
        root = folder.parents[2]
        status, report, protocol = run_status77.read_run(root, run_id, activation=str(root / ".harness77/config.json"))
    elif folder.parent.name == "runs":
        status, report, protocol = run_status77.read_review_run(folder.parents[1], run_id)
    else:
        raise ValueError("Нужен результат run или accept-patch")
    if not (report and protocol and status["status"] == "completed" and status["backend"] == "native"
            and status["run_id"] == report["run_id"] == run_id and status["freshness"] == "inputs_match"
            and status["one_c_started"] is True and status["platform_checked"] is True
            and status["result"] == status["tests"] == "passed"
            and status["cleanup"]["status"] == "verified"):
        raise ValueError("Нужен успешный нативный прогон с проверенными входами, тестами и очисткой копии")
    md = report.get("configuration") or {}
    md_hash = md.get("sha256") or report["platform"].get("pinned_hashes", {}).get("1Cv7.MD")
    return dict(run_id=run_id, md_sha256=md_hash, ert_sha256=report["artifact"]["sha256"],
                source_sha256=status["input_version"]["source_sha256"],
                protocol_sha256=report["platform_protocol"]["sha256"])


def capture(folders):
    """Only connect reads original evidence. Never put its paths or report text in the static project."""
    try:
        if len(folders) > MAX_RUNS:
            raise ValueError("Слишком много примеров")
        return validate([_verified(Path(path).absolute()) for path in folders])
    except (ConnectionBlocked, project_status77._UnsafePath, KeyError, TypeError, OSError) as error:
        raise ValueError("Не удалось подтвердить версию MD и ERT по результату запуска") from error
