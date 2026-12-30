"""Read document form facts from one immutable MD snapshot (task 124)."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re
import struct

from . import browser77, form77, lint77, md77, metadata77, project_status77
from .ert_module import CompoundFile, DIALOG_STREAM, MODULE_STREAM, ErtError, decode_dialog, parse_dialog


LIMIT = 8192
MAX_MD = 64 << 20
LOCAL_PATH = re.compile(r'[a-zA-Z]:[/\\]|\\\\|(?:^|["\s])/(?:[^/\s]+/)+')
SECTIONS = ("matches", "calls", "fields", "gaps", "out_of_scope")
OUTPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "tool": {"const": "context"}, "schema_version": {"const": 1},
        "version": {"type": ["string", "null"]}, "platform_checked": {"const": False},
        "code": {"type": ["string", "null"]},
        "status": {"enum": ["found", "ambiguous", "no_match", "incomplete", "blocked"]},
        "match_count": {"type": "integer"}, "next_offset": {"type": ["integer", "null"]},
        "routine": {"type": ["object", "null"]},
        **{key: {"type": "array", "items": {"type": "object"}} for key in SECTIONS},
    },
}
OUTPUT_SCHEMA["required"] = list(OUTPUT_SCHEMA["properties"])
ERRORS = (ErtError, ValueError, KeyError, IndexError, TypeError, struct.error, RecursionError, OverflowError)
DYNAMIC = {"получитьатрибут", "getattr", "getattribute", "установитьатрибут", "setattr", "setattribute",
           "вычислить", "eval", "execute", "выполнить", "создатьобъект", "createobject",
           "открытьформу", "openform", "получитьреквизит", "получитьатрибутпоформе"}


def result(code=None, version=None):
    return dict(tool="context", schema_version=1, version=version, code=code, platform_checked=False,
                status="blocked" if code else "no_match", match_count=0, routine=None, next_offset=None,
                **{key: [] for key in SECTIONS})


def _size(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _page(report, offset, limit, *, sections=SECTIONS, error=result):
    """Offsets count facts, or Unicode characters for an explicitly requested routine."""
    procedure = report.get("routine")
    if procedure:
        text = procedure.pop("text")
        if offset >= len(text):
            return result("invalid_offset")
        low, high = 0, min(limit, len(text) - offset)
        while low < high:
            mid = (low + high + 1) // 2
            procedure["text"] = text[offset:offset + mid]
            report["next_offset"] = offset + mid if offset + mid < len(text) else None
            if _size(report) <= limit:
                low = mid
            else:
                high = mid - 1
        if not low:
            return result("limit_too_small")
        procedure["text"] = text[offset:offset + low]
        report["next_offset"] = offset + low if offset + low < len(text) else None
        return report

    facts = [(k, v) for k in sections for v in report[k]]
    if offset and offset >= len(facts):
        return error("invalid_offset")
    report.update({k: [] for k in sections})
    report["next_offset"] = max(len(facts), 1000)
    size = _size(report)
    for i in range(offset, len(facts)):
        key, value = facts[i]
        size += _size(value) + (2 if report[key] else 0)
        if size > limit:
            if i == offset:
                return error("limit_too_small")
            report["next_offset"] = i
            return report
        report[key].append(value)
    report["next_offset"] = None
    return report if _size(report) <= limit else error("limit_too_small")


def _streams(container, metadata, owner, report):
    paths = lint77.cfb_paths(container)
    forms = defaultdict(lambda: defaultdict(list))
    for entry in container.directory_entries:
        if entry.object_type != 2 or entry.name not in (DIALOG_STREAM, MODULE_STREAM):
            continue
        path = paths.get(entry.entry_id)
        if not path:
            report["gaps"].append({"code": "unmapped_stream", "stream": entry.name})
            continue
        module = path[:-len(entry.name)] + MODULE_STREAM
        named = md77.module_file(module, metadata)
        if not named:
            continue  # UserHelp is a description.
        _, obj, kind = named
        if not obj or not obj.startswith("Документ.") or kind != "Форма":
            if not owner:
                if kind is None:
                    report["gaps"].append({"code": "unmapped_stream", "stream": entry.name})
                else:
                    report["out_of_scope"].append({"owner": obj, "module": kind, "stream": entry.name})
            continue
        if not owner or owner.casefold() == obj.casefold():
            forms[obj][entry.name].append(entry)
    return forms


def _items(container, dialog, metadata, owner, gaps):
    text = decode_dialog(container.read_stream(dialog))
    tree, frame, controls = form77._read_structure(parse_dialog(text))
    doc = owner.split(".", 1)[1]
    yield {"kind": "form", "name": doc, "caption": frame[form77.FRAME_CAPTION]}
    for control in controls[1:]:
        yield {"kind": "control", "name": control[form77.IDENTIFIER], "caption": control[form77.CAPTION],
               "formula": control[form77.FORMULA], "binding": "unverified"}
    try:
        yield from browser77.columns(tree, controls, metadata, doc)
    except ERRORS:
        gaps.append({"owner": owner, "stream": DIALOG_STREAM, "code": "unknown_browser"})


def _definitions(parsed):
    routines = {}
    for begin, end, symbol in lint77.scopes(parsed):
        if not symbol or end >= len(parsed.tokens):
            continue
        key = symbol.token.key
        routines[key] = (symbol, begin, end, parsed.tokens[end]) if key not in routines else None
    return routines


def _field(owner, attribute):
    return {"address": owner + "." + attribute.name, "part": attribute.part,
            "type": form77.KINDS.get(attribute.code, metadata77.TYPES.get(attribute.code)),
            "length": attribute.length, "precision": attribute.precision, "target": attribute.kind}


def _sites(parsed, fields):
    cls, doc = parsed.source.owner
    sites = {(cls, doc.casefold(), key): set() for key in fields}
    lint77.check_attributes(parsed, lint77.load_catalog(), set(parsed.symbols), set(),
                            reaching={}, attribute_sites=sites)
    return {(site.line, site.column): fields[key]
            for (_, _, key), refs in sites.items() for site in refs if "." not in site.expression}


def _links(parsed, begin, end, routines, sites, source, report):
    """Direct calls and bare owner fields only. No inference about runtime effects."""
    tokens = parsed.tokens
    local = {}
    assignments = defaultdict(list)
    for i in range(begin, end):
        token = tokens[i]
        if token.kind != "id" or i in parsed.header_tokens:
            continue
        origin = dict(source, line=token.line, column=token.column, end_line=token.line)
        previous = tokens[i - 1] if i > begin else None
        lhs = parsed.starts_statement(i, previous) or previous and previous.key in ("для", "for")
        write = lhs and i + 1 < end and tokens[i + 1].text == "="
        if write:
            assignments[token.key].append(token.line)
        if (token.line, token.column) in sites:
            field = sites[token.line, token.column]
            report["fields"].append({"source": origin, "access": "assignment" if write else "read",
                                     **_field(source["owner"], field)})
        if i + 1 >= end or tokens[i + 1].text != "(" or token.key in lint77.KEYWORDS:
            continue
        close = parsed.pairs.get(i + 1)
        if close is None:
            report["gaps"].append({"code": "incomplete_call", "source": origin})
            continue
        origin["end_line"] = tokens[close].line
        direct = lint77.is_unqualified_call(parsed, i)
        target = routines.get(token.key) if direct else None
        call = {"name": token.text, "source": origin, "resolution": "unresolved" if direct else "method"}
        if target:
            symbol, _, _, last = target
            call.update(resolution="local", target={"owner": source["owner"], "module": "Форма",
                        "routine": symbol.name, "kind": symbol.kind,
                        "line": symbol.token.line, "end_line": last.line})
            local[token.key] = target
        elif token.key in DYNAMIC:
            args = lint77.split_arguments(tokens, i + 2, close)
            if args and not (len(args[0]) == 1 and args[0][0].kind == "string"):
                call["resolution"] = "dynamic"
                lines = sorted({n for arg in args[0] if arg.kind == "id" for n in assignments.get(arg.key, ())})
                report["gaps"].append({"code": "dynamic_address", "source": origin,
                                       "name": token.text, "argument_line": args[0][0].line if args[0] else None,
                                       "possible_assignment_lines": lines})
        elif direct and token.key in lint77.load_catalog().calls:
            call["resolution"] = "builtin"
        report["calls"].append(call)
    return local


def _inspect(container, metadata, owner, streams, query, report, routine):
    gaps = report["gaps"]
    if len(streams[DIALOG_STREAM]) != 1:
        gaps.append({"owner": owner, "stream": DIALOG_STREAM, "code": "missing_or_ambiguous_dialog"})
        return
    try:
        items = list(_items(container, streams[DIALOG_STREAM][0], metadata, owner, gaps))
    except ERRORS:
        gaps.append({"owner": owner, "stream": DIALOG_STREAM, "code": "unreadable_dialog"})
        return
    matches = []
    for item in items:
        if query in (item["caption"].strip().casefold(), item["name"].casefold()):
            if LOCAL_PATH.search(item["caption"]):
                item["caption"] = None
            matches.append(dict(item, owner=owner, module="Форма"))
    if not matches:
        return
    report["matches"].extend(matches)
    cls, doc = owner.split(".", 1)
    try:
        fields = metadata.attributes(cls, doc)
    except ERRORS:
        gaps.append({"owner": owner, "code": "unknown_fields"})
        return
    module, routines = None, {}
    if len(streams[MODULE_STREAM]) != 1:
        gaps.append({"owner": owner, "stream": MODULE_STREAM, "code": "missing_or_ambiguous_module"})
    else:
        try:
            raw = md77._module_bytes(container, streams[MODULE_STREAM][0], "Форма")
            text = raw.decode("cp1251").replace("\r\n", "\n").replace("\r", "\n")
            module = lint77.parse(lint77.Source("", "Форма", text, metadata=metadata, owner=(cls, doc)))
            routines = _definitions(module)
            if module.diagnostics:
                gaps.append({"owner": owner, "stream": MODULE_STREAM, "code": "module_syntax"})
        except ERRORS:
            gaps.append({"owner": owner, "stream": MODULE_STREAM, "code": "unreadable_module"})
    if routine:
        target = routines.get(routine.casefold())
        if target:
            symbol, _, _, last = target
            start = next(i for i, (_, s) in module.declarations.items() if s is symbol)
            first = module.tokens[start]
            lines = text.split("\n")[first.line - 1:last.line]
            lines[-1] = lines[-1][:last.column - 1 + len(last.text)]
            lines[0] = lines[0][first.column - 1:]
            report["routine"] = {"owner": owner, "module": "Форма", "name": symbol.name,
                                 "line": first.line, "end_line": last.line, "text": "\n".join(lines)}
        report["matches"].clear()
        return
    local = {}
    for item in matches:
        source = {"owner": owner, "module": "Форма", "kind": item["kind"], "name": item["name"],
                  "caption": item["caption"], "property": "formula"}
        if item.get("binding") == "stored":
            item["field"] = _field(owner, fields[item["name"].casefold()])
        elif item.get("binding") == "unverified":
            gaps.append({"code": "unverified_binding", "source": dict(source, property="binding")})
        if not item.get("formula"):
            continue
        parsed = lint77.parse(lint77.Source("", "Форма", item["formula"], metadata=metadata, owner=(cls, doc)))
        if LOCAL_PATH.search(item["formula"]):
            item["formula"] = None
            gaps.append({"code": "redacted_formula", "source": source})
        if parsed.diagnostics:
            gaps.append({"code": "formula_syntax", "source": source})
        local.update(_links(parsed, 0, len(parsed.tokens), routines, _sites(parsed, fields), source, report))
    if local:
        sites = _sites(module, fields)
        for symbol, begin, end, _ in local.values():
            source = {"owner": owner, "module": "Форма", "routine": symbol.name, "property": "body"}
            _links(module, begin, end, routines, sites, source, report)


def lookup(data, query, *, owner=None, version=None, routine=None, offset=0, limit=LIMIT):
    """One content version covers every source and link in the response."""
    if (not isinstance(query, str) or not 0 < len(query.strip()) <= 256
            or type(offset) is not int or offset < 0 or type(limit) is not int or not 1024 <= limit <= 65536
            or (owner is not None and (not isinstance(owner, str) or
                                      not re.fullmatch(r"Документ\.[^\W\d]\w*", owner, re.I)))
            or (routine is not None and (not owner or not isinstance(routine, str)
                                         or not md77.IDENTIFIER.fullmatch(routine)))
            or (version is not None and (not isinstance(version, str) or not re.fullmatch("[a-f0-9]{64}", version)))):
        return result("invalid_arguments")
    if (routine or offset) and not version:
        return result("version_required")
    if len(data) > MAX_MD:
        return result("md_too_large")
    digest = metadata77.sha256(data)
    if version and version != digest:
        return result("input_changed")
    report = result(version=digest)
    try:
        metadata = metadata77.Metadata(data)
        container = CompoundFile(data)
        documents = _streams(container, metadata, owner, report)
        for address in sorted(documents):
            _inspect(container, metadata, address, documents[address], query.strip().casefold(), report, routine)
    except ERRORS:
        return result("invalid_md")
    if routine:
        if not report["routine"]:
            return result("routine_unavailable")
        report["status"] = "found"
        report["gaps"].clear()
    else:
        report["match_count"] = count = len(report["matches"])
        report["status"] = ("ambiguous" if count > 1 else "found" if count else
                            "incomplete" if report["gaps"] else "no_match")
        report["out_of_scope"].append({"kind": "external_ert"})
    return _page(report, offset, limit)


def read_context(root, activation, arguments):
    """MCP doesn't accept a path. Recheck permission, pin and live lint binding on every page."""
    if (not isinstance(arguments, dict) or "query" not in arguments or
            arguments.keys() - {"query", "owner", "version", "routine", "offset", "limit"} or
            None in arguments.values()):
        return result("invalid_arguments")
    try:
        with project_status77._project_root(root) as project:
            _, local = project_status77._connection(project, activation)
            if "lint" not in local.data["bindings"]:
                return result("md_unbound")
            md = project_status77._bound_file(local, "lint")
            if md.suffix.casefold() != ".md":
                return result("md_unbound")
            return lookup(project.inputs.read(md, limit=MAX_MD + 1), **arguments)
    except project_status77.ConnectionBlocked as exc:
        return result(exc.code)
    except project_status77._UnsafePath:
        return result("unsafe_path")
    except Exception:
        return result("context_unavailable")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 context", description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--owner")
    parser.add_argument("--version")
    parser.add_argument("--routine")
    parser.add_argument("--offset", type=int)
    parser.add_argument("--limit", type=int)
    args = vars(parser.parse_args(argv))
    root = args.pop("project").absolute()
    report = read_context(root, None, {k: v for k, v in args.items() if v is not None})
    print(json.dumps(report, ensure_ascii=False))
    return 2 if report["code"] else 0
