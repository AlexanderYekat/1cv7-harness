"""Find readers, writers and call sites for a metadata object in a permitted project."""

import argparse
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
import re

from . import context77, project_sources77 as sources, source_index77


OUTPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "tool": {"const": "project-links"}, "schema_version": {"const": 1},
        "status": {"enum": ["found", "no_match", "incomplete", "blocked"]},
        "code": {"type": ["string", "null"]}, "platform_checked": {"const": False},
        "owner": {"type": ["string", "null"]}, "md_version": {"type": ["string", "null"]},
        "version": {"type": ["string", "null"]}, "next_offset": {"type": ["integer", "null"]},
        "modules": {"type": "object"}, "link_count": {"type": "integer"}, "gap_count": {"type": "integer"},
        "links": {"type": "array", "items": {"type": "object"}},
        "gaps": {"type": "array", "items": {"type": "object"}},
    },
}
OUTPUT_SCHEMA["required"] = list(OUTPUT_SCHEMA["properties"])


def result(code=None):
    return dict(tool="project-links", schema_version=1, status="blocked" if code else "no_match",
                code=code, platform_checked=False, owner=None, md_version=None, version=None, modules={},
                link_count=0, gap_count=0, links=[], gaps=[], next_offset=None)


def _address(source):
    return tuple(source[key] for key in ("file", "owner", "module", "routine"))


def _related(routines, owner):
    """Trace callers of routines that actually refer to the object, not peers sharing a helper."""
    callers = defaultdict(set)
    related = set()
    for n, routine in enumerate(routines):
        if routine.origin["owner"] == owner:
            related.add(n)
        for link in routine.links:
            if "definition" in link:
                callers[_address(link["definition"])].add(n)
            target = link["target"] or ""
            if link["kind"] in ("object", "field", "form", "query", "method") and (
                    target == owner or target.startswith(owner + ".")):
                related.add(n)
    pending = list(related)
    while pending:
        for caller in callers.get(_address(routines[pending.pop()].origin), ()):
            if caller not in related:
                pending.append(caller)
                related.add(caller)
    return related


def _priority(link, owner):
    """Put incoming ERT/draft references and the owner's own fields and exports first."""
    source = link["source"]
    if source["module"] in ("ERT", "Черновик"):
        return 0
    if source["owner"] == owner and link["kind"] in ("field", "export", "query"):
        return 1
    target = link["target"]
    if target == owner or target.startswith(owner + "."):
        return 2
    return 3


@dataclass
class Graph:
    version: str
    objects: dict
    counts: dict
    routines: list


# Retain just the last graph in this process. It contains no input bytes or
# routine bodies. Reopen the project and hash every input before consulting it.
_last_graph = None


def _graph(snapshot):
    global _last_graph
    graph = _last_graph
    if graph is None or graph.version != snapshot.version:
        index = source_index77.Index(snapshot).build()
        graph = Graph(snapshot.version, index.objects, index.counts, index.routines)
        _last_graph = graph
    return graph


def lookup(snapshot, owner, *, offset=0, limit=context77.LIMIT):
    report = result()
    index = _graph(snapshot)
    owner = index.objects.get(owner.casefold())
    report.update(version=snapshot.version, md_version=snapshot.md_version, owner=owner)
    if not owner:
        return report if not offset else result("invalid_offset")
    related = _related(index.routines, owner)
    other_gaps = []
    for n, routine in enumerate(index.routines):
        if n in related:
            report["links"].extend(routine.links)
            report["gaps"].extend(routine.gaps)
        else:
            # A computed name cannot safely be attributed to this or any other owner.
            other_gaps.extend(dict(gap, scope="unattributed") for gap in routine.gaps
                              if gap["code"] in ("dynamic_name", "unmapped_module", "incomplete_query",
                                                 "module_syntax", "ambiguous_field"))
    report["links"].sort(key=lambda link: _priority(link, owner))
    report["gaps"].extend(other_gaps)
    report.update(modules=index.counts, link_count=len(report["links"]), gap_count=len(report["gaps"]),
                  status="found" if report["links"] else "incomplete" if report["gaps"] else "no_match")
    # Keep response mutations separate from the process cache.
    return deepcopy(context77._page(report, offset, limit, sections=("links", "gaps"), error=result))


def read_links(root, activation, arguments):
    if (not sources.arguments_valid(arguments, {"owner"}, set())
            or not re.fullmatch(r"[^\W\d]\w*\.[^\W\d]\w*", arguments["owner"])):
        return result("invalid_arguments")
    return sources.search(root, activation, arguments, lookup, result)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 project-links", description=__doc__)
    parser.add_argument("owner")
    return sources.command(parser, read_links, argv)
