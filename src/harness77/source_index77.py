"""Static links between routines, metadata fields and project sources (tasks 130–131)."""

from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import PurePath

from . import artifacts, context77, dependencies77, lint77, lint_flow77, md77, metadata77, query77
from .ert_module import CompoundFile, ErtError, decode_source_bytes
from .project_sources77 import Blocked


READ_ATTRIBUTE = {"получитьатрибут", "getattrib", "getattr", "getattribute"}
WRITE_ATTRIBUTE = {"установитьатрибут", "setattrib", "setattr", "setattribute"}


@dataclass
class Routine:
    origin: dict
    text: str
    links: list = field(default_factory=list)
    gaps: list = field(default_factory=list)

    def site(self, token):
        return dict(self.origin, line=token.line, column=token.column, end_line=token.line)

    def gap(self, code, token=None, **details):
        self.gaps.append(dict(code=code, source=self.site(token) if token else self.origin,
                              resolution="unresolved", **details))


def _assignment(parsed, i, begin, end):
    """Only the last field on a statement's left hand side is written."""
    tokens = parsed.tokens
    if i + 1 >= end or tokens[i + 1].text != "=":
        return False
    while i >= begin + 2 and tokens[i - 1].text == ".":
        i -= 2
    prev = tokens[i - 1] if i > begin else None
    return parsed.starts_statement(i, prev) or bool(prev and prev.key in ("для", "for"))


def _field_sites(parsed, own, known, catalog, by_name):
    # L7714 already resolves aliases, shadowed locals and chains of references.
    sites = {key: set() for name in {t.key for t in parsed.tokens if t.kind == "id"}
             for key in by_name.get(name, ())}
    reaching = lint_flow77.reaching_objects(parsed, catalog, own, known | lint77.owner_names(parsed.source, catalog))
    lint77.check_attributes(parsed, catalog, own, known, reaching=reaching, attribute_sites=sites)
    result = defaultdict(list)
    for key, uses in sites.items():
        for site in uses:
            result[site.line, site.column].append(key)
    return result, reaching


def _external(name, raw, metadata):
    if PurePath(name).suffix.casefold() == ".ert":
        compound, entry, _ = artifacts._container(raw)
        text = md77._module_bytes(compound, entry, name).decode("cp1251")
        return lint77.Source(name, "ERT", text, metadata=metadata, dialog=lint77.ert_dialog(compound))
    return lint77.Source(name, "Черновик", decode_source_bytes(raw), metadata=metadata)


def _routine_text(source_lines, first, last):
    # Clip even when two declarations share a line.
    lines = source_lines[first.line - 1:last.line]
    lines[-1] = lines[-1][:last.column - 1 + len(last.text)]
    lines[0] = lines[0][first.column - 1:]
    return "\n".join(lines)


class Index:
    """A request-local index. Never persist project code or accept paths from a search."""

    def __init__(self, snapshot):
        self.snapshot = snapshot
        try:
            self.md = lint77.base_metadata(metadata77.Metadata(snapshot.md))
            self.container = CompoundFile(snapshot.md)
            self.forms = dependencies77.form_addresses(self.container, self.md)
            self.objects = {}
            self.fields = {}
            self.by_name = defaultdict(list)
            for cls, members in self.md.objects().items():
                for key, name in members.items():
                    address = f"{cls}.{name}"
                    self.objects[address.casefold()] = address
                    if cls in lint77.ATTRIBUTE_CLASSES:
                        for attr, value in self.md.attributes(cls, name).items():
                            self.by_name[attr].append((cls, key, attr))
                            self.fields[cls, key, attr] = f"{address}.{value.name}"
        except context77.ERRORS as exc:
            raise Blocked("invalid_md") from exc
        self.routines = []
        self.catalog = lint77.load_catalog()
        self.counts = {"md": 0, "ert": 0, "draft": 0}

    def build(self, *, examples=None):
        try:
            if examples is not None:
                sources = [lint77.Source(self.snapshot.md_name, path,
                           md77._module_bytes(self.container, entry, path).decode("cp1251"),
                           is_global=True, metadata=self.md)
                           for entry, path, _ in md77._module_entries(self.container, self.md) if path == md77.GLOBAL]
            else:
                sources = lint77._container_sources(self.snapshot.md_name, self.container, self.md, True)
            globals_ = [src for src in sources if src.is_global]
            if len(globals_) > 1:
                raise ErtError("Неоднозначный глобальный модуль")
            self.globals = self._parse(globals_[0]) if globals_ else None
            self.exports = dependencies77.global_exports(self.globals)
            self.definitions = context77._definitions(self.globals) if self.globals else {}
            self.known = self.catalog.readable | set(self.exports)
            if self.globals:
                self.known.update(lint77.exported_variables(self.globals))
            if examples is None:
                for src in sources:
                    _, owner, kind = md77.module_file(src.module, self.md)
                    self._module(self.globals if src.is_global else self._parse(src),
                                 owner or ("ГлобальныйМодуль" if src.is_global else None), kind)
                    self.counts["md"] += 1
        except context77.ERRORS as exc:
            raise Blocked("invalid_md") from exc
        for name, raw in self.snapshot.sources.items():
            if examples is not None and name not in examples:
                continue
            try:
                source = _external(name, raw, self.md)
                self._module(self._parse(source), None, source.module, snippets=examples is not None)
                self.counts["ert" if source.module == "ERT" else "draft"] += 1
            except context77.ERRORS as exc:
                raise Blocked("invalid_source") from exc
        return self

    @staticmethod
    def _parse(src):
        src.text = src.text.replace("\r\n", "\n").replace("\r", "\n")
        return lint77.parse(src)

    def _module(self, parsed, owner, module, *, snippets=False):
        src, tokens = parsed.source, parsed.tokens
        base = dict(file=src.path, owner=owner, module=module)
        lines = src.text.split("\n") if snippets else None
        definitions = context77._definitions(parsed)
        starts = {id(s): tokens[i] for i, (_, s) in parsed.declarations.items()}
        own = set(parsed.symbols) | self.exports.keys()
        sites, reaching = _field_sites(parsed, own, self.known, self.catalog, self.by_name)
        queries = {}
        if any(t.key in ("выполнить", "execute") for t in tokens):
            for query in query77.analyze(src.text, self.md, module=True)["queries"]:
                call = query["call"]
                queries[call["line"], call["column"]] = query
        for begin, end, symbol in lint77.scopes(parsed):
            if not symbol and begin == end:
                continue
            origin = dict(base, routine=symbol.name if symbol else None)
            text = ""
            if symbol and end < len(tokens):
                first, last = starts[id(symbol)], tokens[end]
                origin.update(line=first.line, column=first.column, end_line=last.line)
                if snippets:
                    text = _routine_text(lines, first, last)
            routine = Routine(origin, text)
            self.routines.append(routine)
            if not module:
                routine.gap("unmapped_module")
            if parsed.diagnostics:
                routine.gap("module_syntax")
            for i in range(begin, end):
                token = tokens[i]
                location = (token.line, token.column)
                if location in queries:
                    self._query(routine, token, queries[location])
                if token.kind != "id" or i in parsed.header_tokens:
                    continue
                fields = sites.get(location, ())
                if len(fields) > 1:
                    routine.gap("ambiguous_field", token)
                elif fields:
                    access = "write" if _assignment(parsed, i, begin, end) else "read"
                    routine.links.append(dict(kind="field", source=routine.site(token), access=access,
                                              target=self.fields[fields[0]]))
                if i + 1 < end and tokens[i+1].text == "(" and token.key not in lint77.KEYWORDS:
                    self._call(routine, parsed, i, definitions, own, reaching, queries)
            if not snippets:
                # Built-ins and untyped method calls provide context for examples
                # but do not establish a link between project objects.
                routine.links = [link for link in routine.links if link["target"]
                                 and link["kind"] not in ("builtin", "type")]

    @staticmethod
    def _query(routine, token, query):
        if not query["complete"]:
            routine.gap("incomplete_query", token)
        for item in query["fields"]:
            source = dict(routine.origin, line=item["line"], column=item["column"], end_line=item["line"])
            routine.links.append(dict(kind="query", access="read", source=source,
                                      target=item["owner"] + "." + item["name"]))

    def _call(self, routine, parsed, i, definitions, own, reaching, queries):
        tokens, token = parsed.tokens, parsed.tokens[i]
        close = parsed.pairs.get(i+1)
        if close is None:
            routine.gap("incomplete_call", token)
            return
        local = definitions.get(token.key)
        direct = lint77.is_unqualified_call(parsed, i)
        args = lint77.split_arguments(tokens, i + 2, close)
        link = dict(source=routine.site(token), call=token.text, arguments=len(args))
        link["source"]["end_line"] = tokens[close].line
        if direct and token.key in parsed.symbols:
            if not local:
                routine.gap("ambiguous_routine", token, call=token.text)
                return
            symbol = local[0]
            link.update(kind="local", target=symbol.name,
                        definition=dict(routine.site(symbol.token), routine=symbol.name, end_line=local[3].line))
        elif direct and token.key in self.exports:
            definition = self.definitions.get(token.key)
            if not definition:
                routine.gap("missing_definition", token, call=token.text)
                return
            symbol = definition[0]
            link.update(kind="export", target=self.exports[token.key],
                        definition=dict(file=self.snapshot.md_name, owner="ГлобальныйМодуль",
                                        module="ГлобальныйМодуль", routine=symbol.name, line=symbol.token.line,
                                        column=symbol.token.column, end_line=definition[3].line))
        elif not direct and token.key in READ_ATTRIBUTE | WRITE_ATTRIBUTE:
            field = dependencies77._literal(args[0]) if args else None
            types = {(cls, name) for cls, name, _ in reaching.get(i-2, ())}
            if field and len(types) == 1:
                cls, name = next(iter(types))
                address = self.fields.get((cls, name.casefold(), field.casefold()))
                if address:
                    link.update(kind="field", target=address,
                                access="read" if token.key in READ_ATTRIBUTE else "write")
                    routine.links.append(link)
                    return
            routine.gap("unknown_target" if field else "dynamic_name", token, call=token.text, kind="attribute")
            return
        elif (not direct and i >= 2 and token.key in ("выполнить", "execute")
              and (tokens[i-2].line, tokens[i-2].column) in queries):
            link.update(kind="method", receiver="Запрос", target=None)
        else:
            kind, target = (dependencies77.dependency(token, args, own, self.objects, self.forms)
                            if direct else (None, None))
            literal = dependencies77._literal(args[0]) if args else None
            if target and kind == "component" and context77.LOCAL_PATH.search(target):
                routine.gap("redacted_component", token, call=token.text)
                return
            if kind and target:
                link.update(kind=kind, target=target)
            elif kind == "object" and literal and md77.IDENTIFIER.fullmatch(literal) and len(args) == 1:
                link.update(kind="type", target=literal)
            elif kind or token.key in context77.DYNAMIC:
                routine.gap("dynamic_name" if literal is None else "unknown_target", token,
                            call=token.text, kind=kind or "attribute")
                return
            elif direct:
                if token.key not in self.catalog.calls:
                    routine.gap("unknown_call", token, call=token.text)
                    return
                link.update(kind="builtin", target=token.text)
            else:
                types = {(cls, name) for cls, name, _ in reaching.get(i-2, ())}
                if len(types) == 1:
                    cls, name = next(iter(types))
                    link.update(kind="method", target=f"{cls}.{name}", receiver=cls)
                else:
                    link.update(kind="method", target=None, receiver=None)
        routine.links.append(link)
