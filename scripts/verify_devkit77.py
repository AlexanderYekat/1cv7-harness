"""Verify a built ZIP and optionally installed, independently completed exercises."""

import argparse
import io
import json
from pathlib import Path
import sys
import zipfile

KIT = Path(__file__).resolve().parents[1] / "integrations/developer-kit"
sys.path.insert(0, str(KIT))
import kit


def alterations(entries):
    yield "extra", {**entries, "logs/run.json": b"{}"}
    yield "missing", {k: v for k, v in entries.items() if k != "demo/receipt.MD"}
    yield "changed", {**entries, "demo/compare.1s": b""}
    yield "wheel", {**entries, kit.WHEEL: b"another build"}
    for key in ("plugin", "core"):
        manifest = json.loads(entries["manifest.json"])
        manifest[key] = "0.0.0"
        yield key, {**entries, "manifest.json": json.dumps(manifest).encode()}
    name = kit.PLUGIN_ROOT + ".mcp.json"
    changed = json.dumps(kit.mcp_config("other-python")).encode()
    manifest = json.loads(entries["manifest.json"])
    manifest["files"][name] = kit.sha(changed)
    yield "mcp", {**entries, name: changed, "manifest.json": json.dumps(manifest).encode()}


def verify_package(path):
    with zipfile.ZipFile(path) as archive:
        payload = kit.verify(archive)
        entries = dict(payload, **{"manifest.json": archive.read("manifest.json")})
    blocked = []
    for label, files in alterations(entries):
        memory = io.BytesIO()
        with zipfile.ZipFile(memory, "w") as bad:
            for name, value in files.items():
                bad.writestr(name, value)
        with zipfile.ZipFile(memory) as bad:
            try:
                kit.verify(bad)
            except ValueError:
                blocked.append(label)
            else:
                raise ValueError("Пропущена подмена " + label)
    return payload, blocked


def exercise(root, payload):
    server = kit.installed(root, payload)
    status = kit.call(root, server, "project-status", {})
    kit.require(status["modes"]["lint"]["available"] and not status["platform_checked"], "Не подключён пример")
    query = "Статус КМ"
    answer = kit.call(root, server, "context", {"query": query})
    version = kit.sha(payload["demo/receipt.MD"])
    owner = "Документ.ЧекККМ"
    routine = "ПолучитьСтатусПроверкиМарки"
    kit.require(answer["version"] == version and answer["matches"][0]["binding"] == "computed"
                and answer["matches"][0]["formula"] == routine + "()"
                and answer["fields"][0]["address"] == owner + ".МаркаBase64", "Не найден источник статуса")
    more = kit.call(root, server, "context", dict(query=query, owner=owner, version=version, routine=routine))
    kit.require('"Нет марки", "Введена"' in more["routine"]["text"], "Не найден текст функции")
    quantity = kit.call(root, server, "context", dict(query="Количество", owner=owner, version=version))
    calls = [c["name"] for c in quantity["calls"]]
    kit.require(calls == ["Сумма", "ПредложитьСканирование"], "Не найдены вызовы в формуле")
    source = root / "demo/compare.1s"
    lint = kit.call(root, server, "lint", {"paths": [str(source)], "dialog": str(root / "demo/compare-form.json")})
    kit.require(lint["stdout"]["skipped_checks"] == [], "Проверка пропущена")
    original = source.read_bytes() == payload["demo/compare.1s"]
    diagnostics = [(d["rule"], d["line"], d["column"]) for d in lint["stdout"]["diagnostics"]]
    kit.require((lint["exit_code"], diagnostics) == ((1, [("L7726", 2, 15)]) if original else (0, [])),
                "Проверьте диагностику учебного модуля")
    return {"project": status["status"], "version": version, "calls": calls, "original": original,
            "file_sha256": kit.sha(source.read_bytes()), "lint_exit_code": lint["exit_code"],
            "platform_checked": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--installation", type=Path, action="append", default=[])
    args = parser.parse_args()
    roots = [p.resolve(strict=True) for p in args.installation]
    kit.require(len(roots) == len(set(roots)), "Совпали папки установки")
    payload, blocked = verify_package(args.archive)
    result = {"sha256": kit.sha(args.archive.read_bytes()), "blocked": blocked,
              "exercises": [exercise(root, payload) for root in roots]}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
