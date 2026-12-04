"""Intraprocedural reaching values for 7.7 module diagnostics."""
from bisect import bisect_left
from collections import deque
import re

from . import lint77 as lang


# No assignment on this path, an assigned value of unknown type, and known
# origins (object creation or string literal). The finite union converges on loops.
UNASSIGNED = frozenset({None})
UNKNOWN = frozenset({'unknown'})
QUERY = ('object', 'Запрос', '')
EXECUTE = {'выполнить', 'execute'}
INSPECTIONS = {'типзначения', 'valuetype', 'типзначениястр', 'valuetypestr', 'пустоезначение', 'emptyvalue'}


def _expression(parsed, start, end, catalog, own):
    tokens = parsed.tokens
    start, end = lang._ungroup(parsed, start, end)
    if end == start + 1:
        t = tokens[start]
        if t.kind == 'id':
            return t.key, UNKNOWN
    if (start < end and (end-start) % 2 == 1 and tokens[start].kind == 'string'
            and all(tokens[i].kind == 'string' for i in range(start, end, 2))
            and all(tokens[i].text == '+' for i in range(start+1, end, 2))):
        return None, frozenset({('text', tuple(range(start, end, 2)))})
    if (end == start + 4 and catalog.type_functions.get(tokens[start].key) == 'СоздатьОбъект'
            and tokens[start].key not in own and parsed.pairs.get(start+1) == end-1
            and tokens[start+2].kind == 'string'):
        literal = tokens[start+2]
        if literal.key in ('"запрос"', '"query"'):
            return None, frozenset({QUERY})
        md = parsed.source.metadata
        match = lang.TYPE_STRING.fullmatch(literal.text)
        if md and match and not match.group(3):
            cls = lang.OBJECT_CLASSES.get(match.group(1).casefold())
            kind = cls and md.objects()[cls].get(match.group(2).casefold())
            if kind:
                return None, frozenset({('metadata', cls, kind, start)})
    return None, UNKNOWN


_QUERY_TOKENS = re.compile(r'//[^\n]*|"(?:[^"]|"")*"|\x27[^\x27]*\x27|[\w]+|[^\s]')


def _query_literal(token, chars, positions):
    # Unescape "" and remove the module continuation marker. Preserve the
    # source column of each query character, including after an escaped quote.
    for offset, line in enumerate(token.text[1:-1].split('\n')):
        start = 0
        if offset:
            if not line.lstrip().startswith('|'):
                continue
            start = line.index('|') + 1
            chars.append('\n')
            positions.append((token.line + offset, 1))
        col = token.column + 1 if not offset else 1
        j = start
        while j < len(line):
            chars.append(line[j])
            positions.append((token.line + offset, col + j))
            j += 2 if line.startswith('""', j) else 1


def _check_query(parsed, indices, reported):
    """Empty RHS of a source declaration. Keep query and module coordinates distinct."""
    chars, positions = [], []
    for index in indices:
        token = parsed.tokens[index]
        if not token.text.endswith('"'):
            return
        _query_literal(token, chars, positions)
    parts = [m for m in _QUERY_TOKENS.finditer(''.join(chars)) if not m[0].startswith('//')]
    if any(m[0] in {'"', "'"} for m in parts):
        return
    for i in range(1, len(parts)):
        if (parts[i][0] == '=' and parts[i-1][0].isidentifier()
                and (i == 1 or parts[i-2][0] == ';')
                and (i + 1 == len(parts) or parts[i+1][0] == ';')):
            line, column = positions[parts[i].start()]
            if (line, column) in reported:
                continue
            reported.add((line, column))
            parsed.report(lang.Token('punct', '=', line, column), 'L7725',
                          'В тексте запроса после = отсутствует источник значения.', 'warning')


def _end_expression(parsed, start, end):
    tokens = parsed.tokens
    j = start
    while j < end and tokens[j].text != ';' and j not in parsed.recovered_statement_starts:
        if tokens[j].key in lang.STATEMENT_END and (j == start or tokens[j-1].text != '.'):
            break
        j = parsed.pairs.get(j, j) + 1
    return j


def _scope(parsed, begin, end, symbol, catalog, own, excluded, result, checked_queries):
    tokens = parsed.tokens
    ignored = set(excluded)
    if symbol:
        ignored.update(param.key for param in symbol.params)
    writes, first_write, conditional, returns = {}, {}, {}, set()
    assignment_heads, declaration_ids, calls, labels, jumps = set(), set(), {}, {}, {}
    receivers, reads, queries = {}, {}, {}
    branches = []
    for i in range(begin, end):
        t = tokens[i]
        if i in parsed.header_tokens or t.kind != 'id' or i > begin and tokens[i-1].text == '.':
            continue
        key = t.key
        after = tokens[i+1].text if i+1 < end else ''
        if i > begin and tokens[i-1].text == '~':
            if after == ':':
                labels[key] = i
            continue
        if key in lang.IF:
            branches.append(i)
        elif key in lang.ELSIF | lang.ELSE and branches:
            branches[-1] = i
        elif key in ('конецесли', 'endif'):
            if branches:
                branches.pop()
        if key in ('для', 'for') and i+1 < end:
            ignored.add(tokens[i+1].key)
        if key in ('перейти', 'goto') and after == '~' and i+2 < end:
            jumps[i] = tokens[i+2].key
        begins = parsed.starts_statement(i, tokens[i-1] if i > begin else None)
        if begins and key in ('перем', 'var'):
            j = i + 1
            while j < end and tokens[j].text != ';':
                declaration_ids.add(j)
                j += 1
        if begins and key in lang.RETURN:
            returns.add(max(i, _end_expression(parsed, i+1, end)-1))
        elif begins and after == '=' and key not in lang.KEYWORDS:
            stop = _end_expression(parsed, i+2, end)
            if stop > i+2:
                writes[stop-1] = (key, *_expression(parsed, i+2, stop, catalog, own))
                first_write.setdefault(key, i)
                assignment_heads.add(i)
                if branches:
                    conditional.setdefault(key, set()).update(branches[:-1])
                    conditional[key].add(None)  # Also inspect the read after the outermost join.
        if after == '.':
            receivers[i] = key
            if (i+3 < end and tokens[i+2].key in EXECUTE and i+3 in parsed.pairs):
                left, right = lang._ungroup(parsed, i+4, parsed.pairs[i+3])
                queries[i] = _expression(parsed, left, right, catalog, own)
        # Beyond the join an independent conditional may guard on a fact
        # established by the first one (e.g. a newly created empty list). Such
        # reads need predicate/value correlation beyond definite assignment.
        parent = branches[-1] if branches else None
        if (parent in conditional.get(key, ()) and after != '(' and i not in assignment_heads
                and i not in declaration_ids):
            reads[i] = key
    # An argument passed by reference can change even when the subroutine is external.
    # Track such bindings conservatively, including in single-argument member calls.
    tracked = set(first_write) - ignored
    if not tracked:
        return
    for i in range(begin, end):
        if tokens[i].text == '?' and i+1 in parsed.pairs and tokens[i+1].text == '(':
            # The two value arguments execute under separate conditions, as
            # with branches in another Если. Its condition is always read.
            close = parsed.pairs[i+1]
            j = i + 2
            while j < close and tokens[j].text != ',':
                j = parsed.pairs.get(j, j) + 1
            for pos in range(j+1, close):
                reads.pop(pos, None)
        if (tokens[i].kind != 'id' or i+1 not in parsed.pairs or tokens[i+1].text != '('
                or tokens[i].key in lang.KEYWORDS or i in parsed.header_tokens):
            continue
        close = parsed.pairs[i+1]
        if tokens[i].key not in own and tokens[i].key in INSPECTIONS:
            if close == i+3:
                reads.pop(i+2, None)
            continue
        if tokens[i].key in ('сообщить', 'message') and tokens[i].key not in own:
            continue
        # Skip calls with no bare variable arguments. The other arguments cannot
        # replace the binding of a local variable.
        j = i + 2
        while j < close:
            if (tokens[j].key in tracked and tokens[j-1].text in ('(', ',')
                    and tokens[j+1].text in (',', ')')):
                calls.setdefault(close, set()).add(tokens[j].key)
                reads.pop(j, None)
            j = parsed.pairs.get(j, j) + 1

    reads = {i: key for i, key in reads.items() if key in tracked and i > first_write[key]}
    receivers = {i: key for i, key in receivers.items() if key in tracked}
    if not receivers and not reads:
        return
    edges = {i: [target for target, _ in targets] for i, targets in
             lang._flow_branches(parsed, begin, end, refine_types=False).items()}
    edges.update((i, []) for i in returns)
    edges.update((i, [labels[label]] if label in labels else []) for i, label in jumps.items())
    # Store states only at operations that change or observe them.
    points = sorted(set(writes) | set(calls) | set(edges) | set(reads) | set(receivers))
    incoming = {0: {}}
    queue = deque([0])
    while queue:
        p = queue.popleft()
        i = points[p]
        out = incoming[p]
        if i in writes or i in calls:
            out = out.copy()
            for name in calls.get(i, ()):
                out[name] = UNKNOWN
            if i in writes:
                name, alias, value = writes[i]
                if name in tracked:
                    # The LHS has been assigned even if the value copied from the RHS is empty.
                    value = out.get(alias, UNKNOWN) if alias else value
                    out[name] = (value - {None}) | UNKNOWN if None in value else value
        successors = ([bisect_left(points, at) for at in edges[i]] if i in edges else [p+1])
        for n in successors:
            if n >= len(points):
                continue
            old = incoming.get(n)
            if old is None:
                incoming[n] = out
                queue.append(n)
            elif old != out:
                merged = {k: old.get(k, UNASSIGNED) | out.get(k, UNASSIGNED) for k in old.keys() | out.keys()}
                if old != merged:
                    incoming[n] = merged
                    queue.append(n)

    reported = set()
    for p, i in enumerate(points):
        state = incoming.get(p)
        if i in receivers:
            values = state.get(receivers[i], UNASSIGNED) if state is not None else UNASSIGNED
            known_types = all(isinstance(v, tuple) and v[0] == 'metadata' for v in values)
            result[i] = sorted(v[1:] for v in values) if known_types else []
            if i in queries and values == {QUERY}:
                alias, literal_value = queries[i]
                texts = state.get(alias, UNKNOWN) if alias else literal_value
                if all(isinstance(v, tuple) and v[0] == 'text' for v in texts):
                    for _, literals in texts:
                        _check_query(parsed, literals, checked_queries)
        if state is not None and i in reads and reads[i] not in reported:
            values = state.get(reads[i], UNASSIGNED)
            if None in values:
                reported.add(reads[i])
                parsed.report(tokens[i], 'L7724', f'{tokens[i].text} может читаться без присваивания '
                              'на одной из ветвей Если. Начальный тип значения в 7.7 равен 0.', 'warning')


def reaching_objects(parsed, catalog, own, known):
    result, checked_queries = {}, set()
    excluded = set(lang.module_variables(parsed)) | known | (parsed.source.dialog or frozenset())
    for begin, end, symbol in lang.scopes(parsed):
        _scope(parsed, begin, end, symbol, catalog, own, excluded, result, checked_queries)
    return result
