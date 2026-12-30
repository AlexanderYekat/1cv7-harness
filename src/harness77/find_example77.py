"""Look up short examples from reports with matching native run evidence."""

import argparse
from pathlib import PurePath
import re

from . import context77, method_help77, project_sources77 as sources, source_index77


OUTPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "tool": {"const": "find-example"}, "schema_version": {"const": 1},
        "status": {"enum": ["found", "no_match", "blocked"]},
        "code": {"type": ["string", "null"]}, "platform_checked": {"const": False},
        "version": {"type": ["string", "null"]}, "md_version": {"type": ["string", "null"]},
        "match_count": {"type": "integer"}, "next_offset": {"type": ["integer", "null"]},
        "matches": {"type": "array", "items": {"type": "object"}}, "excluded": {"type": "object"},
    },
}
OUTPUT_SCHEMA["required"] = list(OUTPUT_SCHEMA["properties"])
FILLER = set("сделай покажи пример как в из на по с и соседнем соседнего отчете отчёте отчета отчёта".split())
WORDS = re.compile(r"[^\W\d]\w*")


def result(code=None):
    return dict(tool="find-example", schema_version=1, status="blocked" if code else "no_match",
                code=code, version=None, md_version=None, platform_checked=False,
                match_count=0, matches=[], next_offset=None,
                excluded=dict(other_md=0, source_mismatch=0, redacted=0))


def _eligible(snapshot, excluded):
    """A project may mix unrelated, old and current receipts. Only exact pairs are candidates."""
    verified = {}
    for proof in snapshot.examples:
        if proof["md_sha256"] != snapshot.md_version:
            excluded["other_md"] += 1
            continue
        verified[True, proof["ert_sha256"]] = proof
        verified[False, proof["source_sha256"]] = proof
    candidates = {}
    for file in snapshot.sources:
        ert = PurePath(file).suffix.casefold() == ".ert"
        proof = verified.get((ert, snapshot.hashes[file]))
        if proof:
            candidates[file] = proof
        else:
            excluded["source_mismatch"] += 1
    return candidates


def _terms(link):
    terms = set(WORDS.findall((link["target"] or "").casefold()))
    if "call" in link:
        terms.add(link["call"].casefold())
    if link["kind"] in ("builtin", "method"):
        # Match English names to Russian ones only within the same owner, when known.
        for row in _methods(link):
            terms.update(name.casefold() for name in (row["name"], row["name_en"]) if name)
    return terms


def _methods(link):
    owner = "ГлобальныйКонтекст" if link["kind"] == "builtin" else link.get("receiver")
    return method_help77.find(link["call"], owner)


def _dependency(link):
    item = dict(kind=link["kind"], target=link["target"], line=link["source"]["line"])
    for key in ("access", "call", "definition"):
        if key in link:
            item[key] = link[key]
    if item["kind"] in ("builtin", "method"):
        matches = _methods(link)
        if matches:
            item["help"] = {"name": link["call"]}
            if len(matches) == 1:
                item["help"]["owner"] = matches[0]["owner"]
            else:
                item["help"]["alternatives"] = len(matches)
    return item


def _candidate(routine, terms, owner, proof):
    name = routine.origin["routine"]
    if not name or not routine.text or not routine.links or any(g["code"] == "module_syntax" for g in routine.gaps):
        return None
    if owner and not any((r["target"] == owner or (r["target"] or "").startswith(owner + "."))
                         and r["kind"] in ("field", "object", "query", "form", "method") for r in routine.links):
        return None
    hits = terms & {name.casefold()}
    focus = None
    for link in routine.links:
        matched = terms & _terms(link)
        if matched:
            hits.update(matched)
            if focus is None:
                focus = link["source"]["line"]
    if terms and not hits:
        return None
    first = routine.origin["line"]
    lines = routine.text.split("\n")
    center = (focus or first) - first
    start = max(0, min(center - 3, len(lines) - 10))
    end = min(len(lines), start + 10)
    while len(snippet := "\n".join(lines[start:end])) > 1500:
        if end - start == 1:
            return None
        if center - start > end - 1 - center:
            start += 1
        else:
            end -= 1
    dependencies = []
    seen = set()
    for link in sorted(routine.links, key=lambda r: (not first + start <= r["source"]["line"] < first + end,
                                                    r["source"]["line"] != focus)):
        key = (link["kind"], link["target"], link.get("access"), link.get("call"))
        if key not in seen:
            seen.add(key)
            dependencies.append(_dependency(link))
    return dict(source=dict(routine.origin, line=first + start, end_line=first + end - 1,
                            column=1 if start else routine.origin["column"]),
                text=snippet, partial=bool(start or end < len(lines)), matched=sorted(hits),
                evidence=dict(proof, scope="report", backend="native", tests="passed"),
                dependencies=dependencies[:10], dependency_count=len(dependencies),
                gaps=routine.gaps[:3], gap_count=len(routine.gaps))


def lookup(snapshot, query, *, owner=None, offset=0, limit=context77.LIMIT):
    report = result()
    report.update(version=snapshot.version, md_version=snapshot.md_version)
    index = source_index77.Index(snapshot)
    if owner:
        owner = index.objects.get(owner.casefold())
        if not owner:
            return result("unknown_owner")
    words = set(WORDS.findall(query.casefold()))
    terms = words - FILLER
    if not terms and not words.intersection({"отчете", "отчёте", "отчета", "отчёта", "пример"}):
        return result("invalid_arguments")
    candidates = _eligible(snapshot, report["excluded"])
    if candidates:
        for routine in index.build(examples=candidates).routines:
            if context77.LOCAL_PATH.search(routine.text):
                report["excluded"]["redacted"] += 1
                continue
            item = _candidate(routine, terms, owner, candidates[routine.origin["file"]])
            if item:
                report["matches"].append(item)
    report["matches"].sort(key=lambda r: (-len(r["matched"]), r["gap_count"], r["partial"],
                                           r["source"]["file"], r["source"]["line"]))
    report["match_count"] = len(report["matches"])
    if report["matches"]:
        report["status"] = "found"
    return context77._page(report, offset, limit, sections=("matches",), error=result)


def read_examples(root, activation, arguments):
    if not sources.arguments_valid(arguments, {"query"}, {"owner"}):
        return result("invalid_arguments")
    return sources.search(root, activation, arguments, lookup, result)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="harness77 find-example", description=__doc__)
    parser.add_argument("query")
    parser.add_argument("--owner")
    return sources.command(parser, read_examples, argv)
