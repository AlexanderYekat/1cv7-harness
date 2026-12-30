"""Offline installer and stdio client for the harness77 developer kit."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


CORE, PLUGIN = "0.18.0", "1.1.0"
WHEEL = f"harness77-{CORE}-py3-none-any.whl"
MARKET = "local-harness77"
SELECTOR = "harness77@" + MARKET
PLUGIN_ROOT = "marketplace/plugins/harness77/"
PLUGIN_FILES = (".codex-plugin/plugin.json", ".mcp.json", "skills/harness77/SKILL.md")
MARKET_FILES = ("marketplace/.agents/plugins/marketplace.json", *(PLUGIN_ROOT + n for n in PLUGIN_FILES))
DEMO = ("demo/receipt.MD", "demo/compare-form.json", "demo/compare.1s")
FILES = ("__main__.py", "README.md", WHEEL, *DEMO, *MARKET_FILES)
MCP_ARGS = ["-I", "-B", "-X", "utf8", "-m", "harness77", "mcp"]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def verify(archive):
    names = archive.namelist()
    require(sorted(names) == sorted((*FILES, "manifest.json")), "Изменён состав комплекта")
    manifest = json.loads(archive.read("manifest.json"))
    require(manifest["schema_version"] == 1 and (manifest["core"], manifest["plugin"]) == (CORE, PLUGIN),
            "Несовместимые версии")
    payload = {name: archive.read(name) for name in FILES}
    require(manifest["files"] == {name: sha(raw) for name, raw in payload.items()}, "Изменены файлы поставки")
    plugin = json.loads(payload[PLUGIN_ROOT + PLUGIN_FILES[0]])
    require(plugin["name"] == "harness77" and plugin["version"] == PLUGIN and plugin["mcpServers"] == "./.mcp.json",
            "Не совпадает версия или точка входа плагина")
    require(json.loads(payload[PLUGIN_ROOT + ".mcp.json"]) == mcp_config("python"), "Неизвестная команда MCP")
    with zipfile.ZipFile(io.BytesIO(payload[WHEEL])) as wheel:
        require(sorted(wheel.namelist()) == manifest["wheel_members"], "Изменён состав wheel")
        metadata = wheel.read(f"harness77-{CORE}.dist-info/METADATA").decode().split("\n\n", 1)[0].splitlines()
        require("Version: " + CORE in metadata and "Name: harness77" in metadata, "Неизвестная версия wheel")
    return payload


def mcp_config(python):
    return {"mcpServers": {"harness77": {"command": str(python), "args": MCP_ARGS}}}


def run(command, root, *, cwd=None, data=None):
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH", "HARNESS77_LOCAL_CONFIG")}
    env.update(CODEX_HOME=str(root / "codex"), PIP_CONFIG_FILE=os.devnull, PIP_DISABLE_PIP_VERSION_CHECK="1")
    proc = subprocess.run(list(map(str, command)), cwd=cwd or root, env=env, input=data or b"",
                          capture_output=True, timeout=150, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    require(proc.returncode == 0, f"Сбой {Path(command[0]).name} {' '.join(map(str, command[1:5]))}, код {proc.returncode}")
    return proc.stdout


def interpreter(root):
    return root / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def install(root, payload):
    codex = shutil.which("codex")
    require(codex, "Нужен Codex CLI с поддержкой plugin marketplace")
    root.mkdir(parents=True)
    (root / "codex").mkdir()
    python = interpreter(root)
    for name in (WHEEL, *MARKET_FILES, *DEMO, "README.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(mcp_config(python), ensure_ascii=False).encode() if name == PLUGIN_ROOT + ".mcp.json" else payload[name]
        path.write_bytes(raw)
    run([sys.executable, "-I", "-m", "venv", "--without-pip", root / "venv"], root)
    run([sys.executable, "-I", "-m", "pip", "--isolated", "--python", python, "install",
         "--no-index", "--no-deps", "--no-cache-dir", "--no-compile", root / WHEEL], root)
    run([python, "-I", "-B", "-m", "harness77", "connect", "--directory", root / "demo",
         "--lint", "receipt.MD", "--external-python", python], root)
    run([codex, "plugin", "marketplace", "add", root / "marketplace"], root)
    info = json.loads(run([codex, "plugin", "add", SELECTOR, "--json"], root))
    require(info["pluginId"] == SELECTOR and info["version"] == PLUGIN, "Установлен другой плагин")
    cached = Path(info["installedPath"]).resolve(strict=True)
    require(cached.is_relative_to(root / "codex"), "Плагин вне выбранного профиля Codex")
    (root / "plugin.json").write_text(json.dumps({"path": cached.relative_to(root).as_posix()}), encoding="utf-8")


def installed(root, payload):
    python = interpreter(root)
    cached = (root / json.loads((root / "plugin.json").read_bytes())["path"]).resolve(strict=True)
    require(cached.is_relative_to(root / "codex"), "Плагин вне профиля")
    for name in PLUGIN_FILES:
        raw = (cached / name).read_bytes()
        if name == ".mcp.json":
            require(json.loads(raw) == mcp_config(python), "Плагин привязан к другому Python")
        else:
            require(raw == payload[PLUGIN_ROOT + name], "Изменён плагин")
    codex = shutil.which("codex")
    require(codex, "Не найден Codex CLI")
    items = json.loads(run([codex, "plugin", "list", "--marketplace", MARKET, "--json"], root))["installed"]
    require(any(i["pluginId"] == SELECTOR and i["version"] == PLUGIN and i["enabled"] and i["installed"]
                and Path(i["source"]["path"]).resolve() == (root / PLUGIN_ROOT).resolve() for i in items),
            "Плагин не включён в этом профиле Codex")
    require((root / WHEEL).read_bytes() == payload[WHEEL], "Установочный wheel изменён")
    for name in ("demo/receipt.MD", "demo/compare-form.json"):
        require((root / name).read_bytes() == payload[name], "Изменён учебный файл " + name)
    run([python, "-I", "-B", "-c",
         "from harness77 import local_launcher77 as l; import sys; "
         "l.validate_install(sys.executable, sys.argv[1], l.wheel_files(sys.argv[2], sys.argv[1], sys.argv[3]))",
         CORE, WHEEL, sha(payload[WHEEL])], root)
    return json.loads((cached / ".mcp.json").read_bytes())["mcpServers"]["harness77"]


def call(root, server, tool, arguments):
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}]
    data = b"".join(json.dumps(r).encode() + b"\n" for r in requests)
    raw = run([server["command"], *server["args"]], root, cwd=root / "demo", data=data)
    replies = {r["id"]: r["result"] for r in map(json.loads, raw.splitlines()) if "id" in r}
    require(replies[1]["serverInfo"]["version"] == CORE, "Версия ядра MCP отличается")
    tools = {t["name"] for t in replies[2]["tools"]}
    require({"project-status", "context", "lint", "run-status"} <= tools, "Не хватает инструментов MCP")
    response = replies[3]
    if response["isError"]:
        details = response.get("structuredContent", {})
        report = details.get("stdout")
        skipped = report.get("skipped_checks", []) if isinstance(report, dict) else []
        reason = skipped[0]["message"] if skipped else details.get("stderr") or response["content"][0]["text"]
        raise ValueError("Отказ инструмента " + tool + ". " + str(reason)[:1024])
    value = response["structuredContent"]
    if tool == "project-status":
        require(value["status"] == "configured" and value["pinned_version"] == CORE, "Не подключён учебный проект")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("readme", "verify", "install", "status", "context", "lint"))
    parser.add_argument("directory", type=Path, nargs="?")
    parser.add_argument("--query", default="Статус КМ")
    for key in ("owner", "version", "routine"):
        parser.add_argument("--" + key)
    args = parser.parse_args()
    with zipfile.ZipFile(sys.argv[0]) as archive:
        payload = verify(archive)
    if args.action == "readme":
        print(payload["README.md"].decode())
        return 0
    result = {"core": CORE, "plugin": PLUGIN, "wheel_sha256": sha(payload[WHEEL]), "platform_checked": False}
    if args.action != "verify":
        if not args.directory:
            parser.error("Укажите папку установки")
        root = args.directory.resolve()
        if args.action == "install":
            install(root, payload)
        server = installed(root, payload)
        tool, arguments = "project-status", {}
        if args.action == "context":
            tool = "context"
            arguments = {k: getattr(args, k) for k in ("query", "owner", "version", "routine") if getattr(args, k)}
        elif args.action == "lint":
            tool, arguments = "lint", {"paths": [str(root / "demo/compare.1s")],
                                       "dialog": str(root / "demo/compare-form.json")}
        result.update(tool=tool, response=call(root, server, tool, arguments))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return result["response"]["exit_code"] if args.action == "lint" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(json.dumps({"status": "blocked", "reason": str(error)}, ensure_ascii=False))
        sys.exit(2)
