"""Статическая проверка текста запроса 7.7 по явно выбранному MD (задача 148)."""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

from . import lint77, lint_flow77, metadata77
from .ert_module import ErtError
from .report77 import BLOCKED, FAILED, PASSED


def _site(token: lint77.Token) -> dict:
    return dict(text=token.text, line=token.line, column=token.column)


def _issue(rule, message, site, *, limit=False, **details):
    return dict(rule=rule, message=message, **site, **details, limit=limit,
                severity="warning" if limit or rule == "L7725" else "error")


def _status(issues):
    if any(d["limit"] for d in issues):
        return BLOCKED
    return FAILED if issues else PASSED


_MAX_PARTS = 4096
_Paths = tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class _Gap:
    at: int
    reason: str
    variants: tuple[int, ...] = ()
    # Для L7725 важны и порядок литералов, и границы отдельных вариантов.
    paths: _Paths = ()
    # При передаче по ссылке at различает аргументы одного вызова.
    # Причину утраты значения показываем на имени вызываемой подпрограммы.
    call: int | None = None


# Текст храним как индексы исходных литералов с явными пропусками.
# В основной отчёт включаем только операторы общего префикса.
_Text = tuple[int | _Gap, ...]
_QUERY, _MAYBE_QUERY, _OTHER = "query", "maybe_query", "other"
_CONSTRUCTORS = {"создатьобъект", "createobject"}
_BAD_CHOICE = "Для ?(условие, значение, значение) нужны три непустых выражения."


@dataclass(frozen=True)
class _Value:
    # Один и тот же результат ?() может использоваться как текст и как
    # получатель метода. Копия должна сохранять обе характеристики.
    text: _Text | None
    receiver: str | None = None
    # При копировании меняется место записи, а происхождение текста остаётся.
    write: int | None = None


_UNASSIGNED = _Value((), _MAYBE_QUERY)


def _literal_paths(value: _Text) -> _Paths:
    """Полностью известные варианты одной развилки с общим началом и концом."""
    for i, part in enumerate(value):
        if isinstance(part, _Gap):
            prefix, suffix = value[:i], value[i+1:]
            # Две развилки могут зависеть от одного условия. Декартово
            # произведение породило бы тексты, которых нет ни на одном пути.
            if not part.paths or any(isinstance(p, _Gap) for p in suffix):
                return ()
            if sum(len(path) + len(value) - 1 for path in part.paths) > _MAX_PARTS:
                return ()
            return tuple(prefix + path + suffix for path in part.paths)
    return (value,)


def _join_text(left: _Text, right: _Text, at: int) -> _Text:
    if left == right:
        return left
    n = 0
    while n < min(len(left), len(right)) and left[n] == right[n]:
        n += 1
    variants = set()
    for part in left[n:] + right[n:]:
        variants.update((part,) if isinstance(part, int) else part.variants or (part.at,))
    # Пустое значение целой переменной означает отсутствие присваивания.
    # Пустой хвост после общего префикса, напротив, допустим.
    a = _literal_paths(left[n:]) if left else ()
    b = _literal_paths(right[n:]) if right else ()
    paths = tuple(dict.fromkeys(a + b)) if a and b else ()
    if sum(map(len, paths)) > _MAX_PARTS:
        paths = ()
    return left[:n] + (_Gap(at, "Разные значения на ветвях модуля.", tuple(sorted(variants)), paths),)


def _join(left: _Value, right: _Value, at: int, *, choice=False) -> _Value:
    # Пропускаем неизменённую привязку. Две записи даже одной копии
    # имеют разные write и требуют такой же проверки типа, как ?().
    if not choice and left == right:
        return left
    if left.text is None or right.text is None:
        return _Value(None, left.receiver if left.receiver == right.receiver else _MAYBE_QUERY)
    text = _join_text(left.text, right.text, at)
    receiver = (left.receiver or right.receiver) if _literal_paths(text) else _MAYBE_QUERY
    return _Value(text, receiver)


class _Module:
    """Внутри одной области видимости переносим привязки до места вызова."""

    def __init__(self, text, issues):
        self.parsed = lint77.parse(lint77.Source("<текст>", "", text))
        self.tokens = self.parsed.tokens
        self.openings = {close: start for start, close in self.parsed.pairs.items()}
        self.shared = set(lint77.module_variables(self.parsed)) if self.parsed.declarations else set()
        self.issues = issues
        self.bad_strings = set()
        for d in self.parsed.diagnostics:
            if d.rule == "L7701":
                self.bad_strings.add((d.line, d.column))
            issues.append(_issue(d.rule, d.message, dict(line=d.line, column=d.column), limit=True))

    def parts(self, start, end, separator):
        """Границы слагаемых или аргументов вне вложенных скобок."""
        i = start
        while i < end:
            if self.tokens[i].text == separator:
                yield start, i
                start = i + 1
            i = self.parsed.pairs.get(i, i) + 1
        yield start, end

    def has_operand(self, start, end):
        # Как в проверке заголовка Если в lint77, одних скобок и НЕ недостаточно.
        ts = self.tokens
        start, end = lint77._ungroup(self.parsed, start, end)
        return any(ts[i].kind in {"id", "number", "string", "date"}
                   and (ts[i].key not in lint77.LOGICAL_OPERATORS or (i > start and ts[i-1].text == "."))
                   for i in range(start, end))

    def flow(self, begin, end):
        edges = lint77._flow_branches(self.parsed, begin, end, refine_types=False)
        joins = {}
        self.choices, self.bad_choices = {}, {}
        # Справа налево, чтобы к началу ?() уже знать первую ошибку внутри.
        first_bad = end
        for i in range(end-1, begin-1, -1):
            if self.tokens[i].text != "?" or i+1 not in self.parsed.pairs:
                continue
            close = self.parsed.pairs[i+1]
            args = list(self.parts(i+2, close, ","))
            if self.tokens[i+1].text != "(" or len(args) != 3 or not all(self.has_operand(*a) for a in args):
                first_bad = i
                self.bad_choices[i] = i
                continue
            # После условия обе ветви получают одно и то же состояние.
            # Первая перепрыгивает через вторую к общей закрывающей скобке.
            (_, split), (yes, skip), (no, _) = args
            edges[split] = [(yes, None), (no, None)]
            edges[skip] = [(close, None)]
            joins[close] = i
            self.choices[i] = args[1:]
            if first_bad < split:
                self.bad_choices[i] = first_bad
        return edges, joins

    def expression(self, start, end, reads, depth=0) -> _Value:
        ts, parsed = self.tokens, self.parsed
        start, end = lint77._ungroup(parsed, start, end)
        if start == end:
            return _Value((_Gap(start-1, "Нет выражения текста запроса."),))
        if depth >= 100:
            return _Value((_Gap(start, "Слишком глубокая вложенность выражения."),))
        t = ts[start]
        if end == start + 1:
            if t.kind == "string" and (t.line, t.column) not in self.bad_strings:
                return _Value((start,))
            if start in reads:
                return reads[start]
            if t.kind == "id":
                # Внешнее имя, в том числе параметр, может обозначать Запрос.
                return _Value((_Gap(start, "Значение имени не установлено статически."),), _MAYBE_QUERY)
        if (end >= start + 3 and t.key in _CONSTRUCTORS
                and t.key not in parsed.symbols and ts[start+1].text == "("
                and parsed.pairs.get(start+1) == end-1):
            arg = self.expression(start+2, end-1, reads, depth+1).text
            paths = () if arg is None else _literal_paths(arg)
            types = {_QUERY if self.decode(path)[0].casefold() in {"запрос", "query"} else _OTHER
                     for path in paths}
            return _Value(None, types.pop() if len(types) == 1 else _MAYBE_QUERY)
        if t.text == "?" and parsed.pairs.get(start+1) == end-1:
            # Условие не вычисляем, но ошибка вложенного ?() не позволяет
            # подтвердить текст даже при совпадении обеих ветвей.
            if start in self.bad_choices:
                return _Value((_Gap(self.bad_choices[start], _BAD_CHOICE),), _MAYBE_QUERY)
            left, right = (self.expression(a, b, reads, depth+1) for a, b in self.choices[start])
            return _join(left, right, start, choice=True)
        pieces = list(self.parts(start, end, "+"))
        if len(pieces) == 1:
            return _Value((_Gap(start, "Значение выражения не установлено статически."),))
        result = []
        for a, b in pieces:
            value = self.expression(a, b, reads, depth+1).text
            if value is None:
                value = (_Gap(a, "Вместо строки указан объект."),)
            if len(result) + len(value) > _MAX_PARTS:
                return _Value((*result, _Gap(a, "Слишком много фрагментов текста.")))
            result.extend(value)
        return _Value(tuple(result))

    def calls(self):
        diagnostics = sorted((d.line, d.column) for d in self.parsed.diagnostics)
        first = 0
        for begin, end, symbol in lint77.scopes(self.parsed):
            # В scopes заголовок не входит в тело. Относим диагностику на
            # открывающем и закрывающем слове к самой подпрограмме.
            stop = len(diagnostics)
            if end < len(self.tokens):
                token = self.tokens[end]
                split = bisect_right if symbol else bisect_left
                stop = split(diagnostics, (token.line, token.column))
            for call, value, limited in self.scope(begin, end, symbol):
                yield call, value, limited or first < stop
            first = stop

    def receiver_span(self, begin, dot):
        """Имя, встроенный конструктор или условный получатель слева от точки."""
        ts = self.tokens
        start = dot - 1
        if ts[start].text in {")", "]"} and start in self.openings:
            start = self.openings[start]
            # В Фабрика(З).Выполнить(...) скобки содержат аргумент,
            # а в (З).Выполнить(...) группируют самого получателя.
            if start > begin:
                prev = ts[start-1]
                if prev.text == "?" or (prev.kind == "id" and
                        (prev.key not in lint77.KEYWORDS or start > begin+1 and ts[start-2].text == ".")):
                    start -= 1
        if start > begin and ts[start-1].text == ".":
            return None
        start, end = lint77._ungroup(self.parsed, start, dot)
        if start == end:
            return None
        if ts[start].kind == "id" and end == start+1:
            return start, end
        if (ts[start].text == "?" or ts[start].key in _CONSTRUCTORS) and self.parsed.pairs.get(start+1) == end-1:
            return start, end
        return None

    def grouped_method(self, start, end):
        """Индекс метода в (З).Метод() или ?(Ф, З, З).Метод()."""
        ts = self.tokens
        opening = start+1 if ts[start].text == "?" else start
        close = self.parsed.pairs.get(opening)
        if (close is not None and close+3 < end and ts[opening].text == "("
                and ts[close+1].text == "." and ts[close+2].kind == "id"
                and ts[close+3].text == "("):
            return close+2
        return None

    def recover_separators(self, begin, end):
        """Дополнить границы lint77 до поиска концов выражений. Вернуть первую спорную границу."""
        ts, parsed = self.tokens, self.parsed
        limit_from = end
        head = i = begin
        while i < end:
            at = i
            # Сравнения и вызовы внутри аргументов не начинают оператор.
            i = parsed.pairs.get(at, at) + 1
            # После точки «Цикл» и «Тогда» завершают путь к свойству.
            # Сохраняем явные границы, уже восстановленные линтером (L7719).
            member = at >= begin+2 and ts[at-2].text == "." and ts[at-1].kind == "id"
            if (at == begin or at in parsed.header_tokens or at in parsed.recovered_statement_starts
                    or not member and parsed.starts_statement(at, ts[at-1])):
                head = at
                continue
            prev, token = ts[at-1], ts[at]
            ends_value = (prev.kind in {"number", "string", "date"} or prev.text in {")", "]"}
                          or prev.kind == "id" and (member or prev.key not in lint77.KEYWORDS))
            if not member and lint77.CLOSE.get(prev.key) == "if":
                if token.text == ";" or token.key in lint77.STATEMENT_END:
                    continue
            elif not ends_value or (prev.line, prev.column) in self.bad_strings:
                continue
            elif token.text in {"(", "?"}:
                method = self.grouped_method(at, end)
                if method is None:
                    continue
                if token.text == "(" and prev.kind == "id":
                    # Имя (З) может быть вызовом функции с аргументом З.
                    # Не приписываем её результату тип сгруппированного имени.
                    spaced = prev.line != token.line or prev.column + len(prev.text) != token.column
                    constructor = not member and prev.key in _CONSTRUCTORS and prev.key not in parsed.symbols
                    if (spaced and not constructor and ts[method].key in lint_flow77.EXECUTE
                            and lint77._statement_head(parsed, head)[0] in {"assignment", "return"}
                            and self.receiver_span(at, method-1)):
                        message = "После имени возможны аргументы функции или пропуск «;» перед получателем."
                        self.issues.append(_issue("unsupported", message, _site(token), limit=True))
                        limit_from = min(limit_from, at)
                    continue
            elif token.key not in lint77.STATEMENT_OPENERS and not lint77._statement_head(parsed, at)[0]:
                continue

            # Только наш экземпляр Parsed. Теперь starts_statement и
            # _end_expression видят одну и ту же границу с обеих сторон.
            parsed.recovered_statement_starts.add(at)
            head = at
            limit_from = min(limit_from, at)
            lines = prev.text.split("\n")
            site = dict(line=prev.line + len(lines)-1,
                        column=(prev.column if len(lines) == 1 else 1) + len(lines[-1]))
            self.issues.append(_issue("L7719", "Между операторами пропущен символ «;».", site, limit=True))
        return limit_from

    def scope(self, begin, end, symbol):
        ts, parsed = self.tokens, self.parsed
        params = {param.key for param in symbol.params} if symbol else set()
        executes, writes, invalidate, returns = {}, {}, {}, set()
        limit_from = self.recover_separators(begin, end)
        unsupported, jump = end, None
        for i in range(begin, end):
            t = ts[i]
            if t.kind != "id" or i in parsed.header_tokens:
                continue
            member = i > begin and ts[i-1].text == "."
            if not member:
                if t.key in {"перейти", "goto"}:
                    jump = t
                elif t.key in {"пока", "while", "для", "for", "попытка", "try"}:
                    unsupported = min(unsupported, i)
                elif t.key in lint77.RETURN:
                    returns.add(lint_flow77._end_expression(parsed, i+1, end)-1)
            if i+1 >= end:
                continue
            if (not member and ts[i+1].text == "=" and t.key not in lint77.KEYWORDS
                    and parsed.starts_statement(i, ts[i-1] if i > begin else None)):
                stop = lint_flow77._end_expression(parsed, i+2, end)
                writes[stop-1] = (t.key, i+2, stop)
            if ts[i+1].text != "(" or i+1 not in parsed.pairs or (not member and t.key in lint77.KEYWORDS):
                continue
            close = parsed.pairs[i+1]
            if member and i >= begin+2 and t.key in lint_flow77.EXECUTE:
                # К закрывающей скобке уже учтены эффекты вложенных вызовов.
                span = self.receiver_span(begin, i-1)
                if span:
                    executes[close] = (*span, i+2)
            # Посторонний вызов может изменить переданную по ссылке переменную.
            if (t.key not in parsed.symbols and not member
                    and t.key in lint_flow77.INSPECTIONS | _CONSTRUCTORS | {"сообщить", "message"}):
                continue
            for a, b in self.parts(i+2, close, ","):
                a, b = lint77._ungroup(parsed, a, b)
                if b == a+1 and ts[a].kind == "id":
                    # Вызов может независимо изменить и текст, и тип каждого аргумента.
                    gap = _Gap(a, "Вызов мог изменить аргумент по ссылке.", call=i)
                    invalidate.setdefault(close, {})[ts[a].key] = _Value((gap,), _MAYBE_QUERY)
        if not executes:
            return
        if jump:
            self.issues.append(_issue("control_flow", "Возможен переход по метке в области вызова.",
                                      _site(jump), limit=True))
            return
        if unsupported < max(executes):
            self.issues.append(_issue("control_flow", "Вызовы начиная с цикла или Попытки не проверены.",
                                      _site(ts[unsupported]), limit=True))

        edges, joins = self.flow(begin, end)
        reported = set()
        # Все поддержанные переходы ведут вперёд. Присваивание вступает
        # в силу после последнего токена правой части, включая вложенные вызовы.
        incoming, reads = {begin: {}}, {}
        for i in range(begin, unsupported):
            env = incoming.pop(i, None)
            if env is None:
                continue
            # В Т + Дополнить(Т) первое чтение предшествует вызову, а в
            # ?(Смена(Т), Т, Т) обе ветви видят уже неизвестное значение.
            if ts[i].text == ";":
                reads.clear()
            elif ts[i].kind == "id" and ts[i].key in env:
                reads[i] = env[ts[i].key]
            receiver = None
            if i in executes:
                obj, stop, start = executes[i]
                obj_value = env.get(ts[obj].key, _UNASSIGNED) if stop == obj+1 else self.expression(obj, stop, reads)
                receiver = obj_value.receiver
                if receiver == _QUERY:
                    value = self.expression(start, i, reads).text
                    if value is None:
                        value = (_Gap(start, "Вместо строки указан объект."),)
                    guard = next((error for at, error in self.bad_choices.items()
                                  if at < obj < parsed.pairs[at+1]), None)
                    if guard is not None and guard not in reported:
                        self.issues.append(_issue("unsupported", _BAD_CHOICE, _site(ts[guard]), limit=True))
                        reported.add(guard)
                    yield _site(ts[obj]), value, i >= limit_from or guard is not None
                elif receiver == _MAYBE_QUERY:
                    self.issues.append(_issue("receiver", "Не удалось подтвердить тип получателя Запрос.",
                                              _site(ts[obj]), limit=True))
            if i in invalidate and receiver != _QUERY:
                env = {**env, **invalidate[i]}
            if i in writes:
                name, a, b = writes[i]
                value = self.expression(a, b, reads)
                if name in params or name in self.shared:
                    reason = ("Формальные параметры могут ссылаться на одну переменную." if name in params
                              else "Общая переменная модуля не является локальной.")
                    value = _Value((_Gap(a-2, reason),), _MAYBE_QUERY)
                new_receiver = value.receiver
                if (name in env and env[name].receiver in (_QUERY, _MAYBE_QUERY)
                        and value.text and len(value.text) == 1 and isinstance(value.text[0], _Gap)
                        and not value.text[0].paths):
                    # Неизвестное переприсваивание не доказывает смену типа.
                    new_receiver = _MAYBE_QUERY
                env = {**env, name: _Value(value.text, new_receiver, a-2)}
            if i in returns:
                continue
            for dest, _ in edges.get(i, [(i+1, None)]):
                if dest not in incoming:
                    incoming[dest] = env
                else:
                    other = incoming[dest]
                    incoming[dest] = {k: _join(env.get(k, _UNASSIGNED), other.get(k, _UNASSIGNED), joins.get(dest, i))
                                      for k in env.keys() | other.keys()}

    def decode(self, value: _Text):
        chars, positions, fragments = [], [], []
        prefix = True
        for part in value:
            if isinstance(part, _Gap):
                prefix = False
                site = part.call if part.call is not None else part.at
                gap = dict(**_site(self.tokens[site]), reason=part.reason)
                if part.variants:
                    gap["alternatives"] = [_site(self.tokens[i]) for i in part.variants]
                fragments.append(gap)
                continue
            token = self.tokens[part]
            literal, coords = [], []
            lint_flow77._query_literal(token, literal, coords)
            fragments.append(dict(**_site(token), value="".join(literal)))
            if prefix:
                chars.extend(literal)
                positions.extend(coords)
        return "".join(chars), positions, fragments

    def check_alternatives(self, value: _Text, issues):
        """Сверить L7725 в полных вариантах, не дублируя общий префикс."""
        reported = {(d["line"], d["column"]) for d in issues if d["rule"] == "L7725"}
        parsed = lint77.Parsed(self.parsed.source, self.tokens, [])
        for path in _literal_paths(value):
            lint_flow77._check_query(parsed, path, reported)
        for d in sorted(parsed.diagnostics, key=lambda d: (d.line, d.column)):
            site = dict(text="=", line=d.line, column=d.column)
            issues.append(_issue(d.rule, d.message, site, alternative=True))


# Свой набор токенов запроса. В частности, & в начале строки здесь
# не директива модуля. Разделители внутри строк, дат и комментариев скрыты.
# Повтор *+ запрещает откат к первой кавычке из пары "" при поиске конца
# строки. Если конца нет, отдельным токеном станет открывающая кавычка.
_TOKEN = re.compile(
    r'//[^\n]*|"(?:[^"\n]|"")*+"|\'[^\'\n]*\'|[^\W\d]\w*|\d+(?:\.\d+)?|<>|<=|>=|[^\s\ufeff]'
)
_FUNCTIONS = {"сумма", "минимум", "максимум", "начост", "коност", "приход", "расход"}
_SELF = {"Справочник": "текущийэлемент", "Документ": "текущийдокумент"}


@dataclass(frozen=True)
class _Token:
    text: str
    offset: int

    @property
    def key(self):
        return self.text.casefold()


def _path(tokens):
    return (len(tokens) % 2 == 1 and all(t.text.isidentifier() for t in tokens[::2])
            and all(t.text == "." for t in tokens[1::2]))


@dataclass
class _Binding:
    declaration: dict
    path: str
    resolved: bool = False
    target: tuple[str, str] | None = None


class _Query:
    def __init__(self, md, kind_counts, text, positions, fragments, call):
        self.md, self.text, self.positions = md, text, positions
        self.kind_counts = kind_counts
        self.issues = []
        self.bindings = {}
        self.result = dict(call=call, fragments=fragments, sources=[], fields=[], references=[],
                           parameters=[], conditions=[], groupings=[], functions=[], period=None)
        for fragment in fragments:
            if "reason" in fragment:
                self.issues.append(_issue("dynamic", fragment["reason"], fragment, limit=True))
        self.partial = bool(self.issues)

    def site(self, first, last=None):
        last = last or first
        line, column = self.positions[first.offset]
        return dict(text=self.text[first.offset:last.offset + len(last.text)], line=line, column=column)

    def problem(self, token, message, rule="unsupported", *, limit=True, **details):
        self.issues.append(_issue(rule, message, self.site(token), limit=limit, **details))

    def statements(self):
        statement = []
        for match in _TOKEN.finditer(self.text):
            word = match[0]
            if word.startswith("//"):
                continue
            if word in {'"', "'"}:
                if not self.partial:
                    self.problem(_Token(word, match.start()), "Не закрыт строковый литерал или дата.")
                    # Ниже могут оставаться объявления имён из уже прочитанных условий.
                    self.partial = True
                return
            if word == ";":
                if statement:
                    yield statement
                    statement = []
            else:
                statement.append(_Token(word, match.start()))
        # За неизвестной вставкой может скрываться продолжение имени,
        # литерала или комментария. Даже «А =» здесь ещё не L7725.
        if statement and not self.partial:
            yield statement

    def check_path(self, parts, usage, binding=None):
        """Проверить путь от класса MD или от цели уже проверенной переменной."""
        path = ".".join(t.text for t in parts)
        if binding:
            path = binding.path + path[len(parts[0].text):]
            owner, fields = binding.target, parts[1:]
            if not binding.resolved:
                return False, None
        else:
            cls = lint77.OBJECT_CLASSES.get(parts[0].key)
            if not cls or len(parts) < 3:
                self.problem(parts[0], "Нужен путь Класс.Объект.Поле поддержанного класса.", path=path)
                return False, None
            if self.md is None:
                return False, None
            name = self.md.objects()[cls].get(parts[1].key)
            if name is None:
                self.problem(parts[1], f"В MD отсутствует объект {cls}.{parts[1].text}.",
                             "unknown_object", limit=False, path=path, segment=parts[1].text)
                return False, None
            owner, fields = (cls, name), parts[2:]

        for field in fields:
            if owner is None:
                self.problem(field, f"В MD не установлена цель ссылки перед {field.text} в {path}.",
                             "unresolved_link", path=path, segment=field.text)
                return False, None
            cls, name = owner
            attr = self.md.attributes(cls, name).get(field.key)
            link_error = None
            if attr:
                target, part, canonical = attr.target, attr.part, attr.name
                if attr.code in {"B", "O"} and attr.number:
                    count = self.kind_counts[attr.code, attr.number]
                    if count != 1:
                        target = None
                        reason = "повторяется" if count else "отсутствует"
                        link_error = f"В MD номер {attr.number} {reason} в классе {metadata77.TYPES[attr.code]}."
            elif _SELF.get(cls) == field.key:
                target, part, canonical = owner, "self", field.text
            else:
                self.problem(field, f"В {cls}.{name} нет реквизита {field.text} (путь {path}).",
                             "unknown_field", limit=False, path=path, segment=field.text)
                return False, None
            self.result["fields"].append(dict(**self.site(field), name=canonical, path=path, usage=usage,
                                              owner=".".join(owner), part=part,
                                              target=".".join(target) if target else None))
            if link_error:
                self.problem(field, link_error, "unresolved_link", path=path, segment=field.text)
                return False, None
            owner = target
        return True, owner

    def declare(self, tokens):
        var, equal, *rhs = tokens
        binding = _Binding(self.site(var), "".join(t.text for t in rhs))
        source = dict(variable=var.text, declaration=binding.declaration, path=binding.path, resolved=False)
        if var.key in self.bindings:
            self.problem(var, "Повторное объявление переменной запроса.", "duplicate", limit=False)
        self.bindings[var.key] = binding
        self.result["sources"].append(source)
        if not rhs:
            self.problem(equal, "В тексте запроса после = отсутствует источник значения.", "L7725", limit=False)
            return
        source.update(self.site(rhs[0], rhs[-1]))
        if not _path(rhs):
            self.problem(rhs[0], "Поддерживается один путь источника через точки.")
            return
        parts = rhs[::2]
        if len(parts) >= 2:
            source.update(object=self.site(parts[0], parts[1]))
        binding.resolved, binding.target = self.check_path(parts, "source")
        source["resolved"] = binding.resolved

    def reference(self, tokens, usage):
        first = tokens[0]
        binding = self.bindings.get(first.key)
        ref = dict(**self.site(first, tokens[-1]), usage=usage, resolved=False)
        self.result["references"].append(ref)
        if binding:
            ref.update(declaration=binding.declaration, path=binding.path + "".join(t.text for t in tokens[1:]))
            ref["resolved"], _ = self.check_path(tokens[::2], usage, binding)
        elif first.key in lint77.OBJECT_CLASSES:
            ref["path"] = "".join(t.text for t in tokens)
            ref["resolved"], _ = self.check_path(tokens[::2], usage)
        elif not self.partial:
            self.problem(first, f"Нет объявления переменной запроса {first.text}.",
                         "unknown_variable", limit=False)

    def parameter(self, tokens, usage):
        in_filter = usage == "condition"
        if in_filter and self.partial and len(tokens) == 1:
            # В непрочитанной части может быть объявление этого имени.
            in_filter = None
        self.result["parameters"].append(dict(**self.site(tokens[0], tokens[-1]), name=tokens[-1].text,
                                              usage=usage, in_filter=in_filter))

    def period(self, stmt):
        if self.result["period"] is not None:
            self.problem(stmt[0], "Повторная граница периода.")
            return
        split = next((i for i, t in enumerate(stmt) if t.key == "по"), None)
        if len(stmt) < 5 or stmt[1].key != "с" or split is None or split <= 2 or split == len(stmt)-1:
            self.problem(stmt[0], "Ожидается Период с <начало> по <конец>.")
            return
        period = self.site(stmt[0], stmt[-1])
        self.result["period"] = period
        for key, bound in (("start", stmt[2:split]), ("end", stmt[split+1:])):
            period[key] = self.site(bound[0], bound[-1])
            if len(bound) == 1 and bound[0].text.startswith("'"):
                period[key]["kind"] = "date"
            elif (len(bound) == 1 or len(bound) == 2 and bound[0].text == "&") and bound[-1].text.isidentifier():
                period[key]["kind"] = "parameter"
                self.parameter(bound, key)
            else:
                self.problem(bound[0], "Граница периода должна быть именем параметра или литералом даты.")

    def condition(self, stmt):
        if len(stmt) < 4 or stmt[1].text != "(" or stmt[-1].text != ")":
            self.problem(stmt[0], "Ожидается Условие(<выражение>).")
            return
        condition = self.site(stmt[0], stmt[-1])
        self.result["conditions"].append(condition)
        params = self.result["parameters"]
        start = len(params)
        if not self.expression(stmt[2:-1]):
            for param in params[start:]:
                param["in_filter"] = None
        condition["parameters"] = [p["name"] for p in params[start:] if p["in_filter"]]

    def expression(self, tokens) -> bool:
        # Проверяем чередование операндов и операций без вычисления значений.
        i, depth, operand = 0, 0, True
        while i < len(tokens):
            t = tokens[i]
            i += 1
            if not operand:
                if t.text == ")" and depth:
                    depth -= 1
                elif t.key in {"=", "<>", ">", "<", "<=", ">=", "в", "и", "или", "+", "-", "*", "/"}:
                    operand = True
                else:
                    self.problem(t, "Ожидалась операция в условии.")
                    return False
                continue
            if t.text == "(":
                depth += 1
                continue
            if t.key in {"не", "+", "-"}:
                continue
            operand = False
            if t.text[0] in "\"'" or t.text[0].isdigit():
                continue
            if t.text == "&" and i < len(tokens) and tokens[i].text.isidentifier():
                self.parameter([t, tokens[i]], "condition")
                i += 1
            elif t.text.isidentifier() and (t.key in self.bindings or t.key not in {"в", "и", "или"}):
                begin = i-1
                while i+1 < len(tokens) and tokens[i].text == "." and tokens[i+1].text.isidentifier():
                    i += 2
                if i < len(tokens) and tokens[i].text == "(":
                    self.problem(t, "Вызовы внутри условия не поддержаны.")
                    return False
                if i == begin+1 and t.key not in self.bindings:
                    self.parameter([t], "condition")
                else:
                    self.reference(tokens[begin:i], "condition")
            else:
                self.problem(t, "Не распознан операнд условия.")
                return False
        if operand or depth:
            self.problem(tokens[-1], "Выражение условия не завершено.")
            return False
        return True

    def clause(self, stmt):
        head = stmt[0]
        if head.key == "период":
            self.period(stmt)
        elif head.key == "условие":
            self.condition(stmt)
        elif head.key == "группировка" and _path(stmt[1:]):
            self.result["groupings"].append(dict(**self.site(head, stmt[-1]),
                                                 by=self.site(stmt[1], stmt[-1])))
            self.reference(stmt[1:], "grouping")
        elif (head.key == "функция" and len(stmt) >= 7 and stmt[1].text.isidentifier()
              and stmt[2].text == "=" and stmt[4].text == "(" and stmt[-1].text == ")"):
            if stmt[3].key not in _FUNCTIONS or not _path(stmt[5:-1]):
                self.problem(stmt[3], "Не поддержана функция или форма её аргумента.")
                return
            self.result["functions"].append(dict(**self.site(head, stmt[-1]), name=stmt[3].text,
                                                 alias=stmt[1].text, argument=self.site(stmt[5], stmt[-2])))
            self.reference(stmt[5:-1], "function")
        else:
            self.problem(head, "Оператор запроса или его форма не поддержаны.")

    def analyze(self, expected, blocked):
        clauses = []
        for stmt in self.statements():
            if len(stmt) >= 2 and stmt[0].text.isidentifier() and stmt[1].text == "=":
                self.declare(stmt)
            else:
                clauses.append(stmt)
        for stmt in clauses:
            self.clause(stmt)
        where = self.result["call"] or dict(text="", line=1, column=1)
        if not self.result["sources"] and not self.issues:
            self.issues.append(_issue("no_source", "Нет объявления источника запроса.", where, limit=True))
        complete = not blocked and _status(self.issues) != BLOCKED
        filters = []
        filtered = {p["name"].casefold() for p in self.result["parameters"] if p["in_filter"]}
        for name in expected:
            used = name.casefold() in filtered
            if not used and not complete:
                used = None
            filters.append(dict(name=name, in_filter=used))
            if used is False:
                self.issues.append(_issue("missing_filter", f"Параметр {name} не найден в условиях отбора.",
                                          where, parameter=name))
        self.result.update(filters=filters, complete=complete, status=_status(self.issues) if complete else BLOCKED)
        return self.result


def _coordinates(text):
    line = column = 1
    for ch in text:
        yield line, column
        if ch == "\n":
            line, column = line + 1, 1
        else:
            column += 1


def analyze(text: str, metadata: metadata77.Metadata | str | Path, *, module: bool = False,
            expect_filter: str | tuple[str, ...] | list[str] = ()) -> dict:
    """Разобрать один запрос или вызовы объекта Запрос в тексте модуля, без исполнения."""
    issues, queries = [], []
    if isinstance(expect_filter, str):
        expect_filter = (expect_filter,)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    kind_counts = Counter()
    try:
        md = metadata if isinstance(metadata, metadata77.Metadata) else metadata77.load(metadata)
        # Построить оба индекса, включая общие реквизиты даже при отсутствии документов.
        lint77.base_metadata(md)
        # В md.names при совпадении номеров остаётся последнее имя, тогда как
        # обратный индекс md.numbers сохраняет все имена в пределах класса.
        kind_counts.update((code, number) for (code, _), number in md.numbers.items())
    except (OSError, ErtError, ValueError, IndexError, RecursionError) as error:
        issues.append(_issue("metadata", f"Не удалось прочитать MD: {error}", {}, limit=True))
        md = None

    if module:
        source = _Module(text, issues)
        inputs = list(source.calls())
        if not inputs and not issues:
            issues.append(_issue("no_query", "Нет подтверждённого вызова объекта Запрос.",
                                 dict(line=1, column=1), limit=True))
    else:
        inputs = [(None, (), False)]
    for number, (call, value, limited) in enumerate(inputs, 1):
        if module:
            known, positions, fragments = source.decode(value)
        else:
            known, positions = text, list(_coordinates(text))
            fragments = [dict(text=text, value=text, line=1, column=1)]
        query = _Query(md, kind_counts, known, positions, fragments, call)
        queries.append(query.analyze(expect_filter, blocked=md is None or limited))
        if module and any(isinstance(part, _Gap) and part.paths for part in value):
            source.check_alternatives(value, query.issues)
        issues.extend(dict(query=number, **d) for d in query.issues)
    status = _status(issues)
    return dict(status=status, complete=status != BLOCKED, metadata=md.public() if md else None,
                queries=queries, diagnostics=issues)


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path, help="Учебный файл 1Cv7.MD")
    parser.add_argument("--text", help="Текст запроса или модуля (по умолчанию stdin в UTF-8)")
    parser.add_argument("--module", action="store_true", help="Разобрать вызовы объекта Запрос в модуле")
    parser.add_argument("--expect-filter", action="append", default=[], metavar="ИМЯ",
                        help="Проверить участие внешнего параметра в отборе каждого запроса")
    args = parser.parse_args(argv)
    try:
        text = args.text if args.text is not None else sys.stdin.buffer.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        issue = _issue("encoding", "Текст на стандартном входе должен быть в UTF-8.", {}, limit=True)
        report = dict(status=BLOCKED, complete=False, metadata=None, queries=[], diagnostics=[issue])
    else:
        report = analyze(text, args.metadata, module=args.module, expect_filter=args.expect_filter)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return {PASSED: 0, FAILED: 1, BLOCKED: 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
