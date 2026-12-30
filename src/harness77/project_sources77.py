"""Explicit, read-only source set for a project bound to a built MD."""

from dataclasses import dataclass
import json
from pathlib import Path, PurePath

from . import context77, example_runs77, history_inputs77, project_status77 as project, run_status77
from .history77 import hash_value
from .report77 import sha256_bytes


MAX_FILES = 256
MAX_SOURCE = 16 << 20
MAX_TOTAL = 128 << 20
Blocked = project.ConnectionBlocked


def source_names(names):
    """Config paths use the project root, never the MCP process's directory."""
    if not isinstance(names, list) or len(names) > MAX_FILES:
        raise Blocked("sources_invalid")
    seen = set()
    for name in names:
        if (not isinstance(name, str) or not 0 < len(name) <= 512
                or any(part in ("", ".", "..") for part in name.split("/"))
                or PurePath(name).anchor or name.casefold() in seen
                or PurePath(name).suffix.casefold() not in (".ert", ".1s", ".bsl")):
            raise Blocked("sources_invalid")
        for part in name.split("/"):
            project._check_name(part)
        seen.add(name.casefold())
    return sorted(names)


def bind_sources(root, lint, paths):
    if not lint or lint.suffix.casefold() != ".md":
        raise ValueError("--source требует --lint с файлом MD")
    try:
        names = source_names([path.as_posix() for path in paths])
        with project._project_root(root) as folder:
            if not all((folder / name).is_file() for name in names):
                raise ValueError("Нет одного из файлов --source")
        return names
    except (Blocked, project._UnsafePath) as exc:
        raise ValueError("Ожидаются уникальные пути ERT, 1S или BSL внутри проекта") from exc


@dataclass
class Snapshot:
    md_name: str
    md: bytes
    sources: dict[str, bytes]
    hashes: dict[str, str]
    version: str
    examples: list

    @property
    def md_version(self):
        return self.hashes[self.md_name]


def read(root, activation, *, version=None, md_version=None):
    """Check the marker and all input identities on every request, including continuations."""
    with project._project_root(root) as folder:
        inputs = type(folder).inputs = run_status77._Snapshot()
        _, local = project._connection(folder, activation)
        if "lint" not in local.data["bindings"]:
            raise Blocked("md_unbound")
        path = project._bound_file(local, "lint")
        if path.suffix.casefold() != ".md":
            raise Blocked("md_unbound")
        md_name = path.relative_to(folder).as_posix()
        data = inputs.read(path, limit=context77.MAX_MD + 1)
        if len(data) > context77.MAX_MD:
            raise Blocked("md_too_large")
        hashes = {md_name: sha256_bytes(data)}
        if md_version and md_version != hashes[md_name]:
            raise Blocked("input_changed")
        sources = {}
        remaining = MAX_TOTAL - len(data)
        for name in source_names(local.data.get("sources", [])):
            item = folder / name
            if not item.is_file():
                raise Blocked("source_missing")
            raw = inputs.read(item, limit=min(MAX_SOURCE, remaining) + 1)
            remaining -= len(raw)
            if remaining < 0 or len(raw) > MAX_SOURCE:
                raise Blocked("source_too_large")
            sources[name] = raw
            hashes[name] = sha256_bytes(raw)
        inputs.confirm(folder)
    examples = example_runs77.validate(local.data.get("example_runs", []))
    current = history_inputs77.digest({"files": hashes, "examples": examples})
    if version and version != current:
        raise Blocked("input_changed")
    return Snapshot(md_name, data, sources, hashes, current, examples)


def arguments_valid(args, required, optional):
    if (not isinstance(args, dict) or not required <= args.keys()
            or args.keys() - required - optional - {"version", "md_version", "limit", "offset"}):
        return False
    for key, value in args.items():
        if key == "limit":
            if type(value) is not int or not 1024 <= value <= 65536:
                return False
        elif key == "offset":
            if type(value) is not int or value < 0:
                return False
        elif not isinstance(value, str) or not 0 < len(value.strip()) <= 256:
            return False
        elif key in ("version", "md_version") and not hash_value(value):
            return False
    return True


def search(root, activation, arguments, lookup, result):
    args = dict(arguments)
    version = args.pop("version", None)
    if args.get("offset") and not version:
        return result("version_required")
    try:
        snapshot = read(root, activation, version=version, md_version=args.pop("md_version", None))
        return lookup(snapshot, **args)
    except Blocked as exc:
        return result(exc.code)
    except project._UnsafePath:
        return result("unsafe_path")
    except (OSError, *context77.ERRORS):
        return result("index_unavailable")


def command(parser, reader, argv):
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--version")
    parser.add_argument("--md-version")
    parser.add_argument("--offset", type=int)
    parser.add_argument("--limit", type=int)
    args = vars(parser.parse_args(argv))
    root = args.pop("project").absolute()
    report = reader(root, None, {k: v for k, v in args.items() if v is not None})
    print(json.dumps(report, ensure_ascii=False))
    return 2 if report["code"] else 0
