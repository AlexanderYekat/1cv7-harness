#!/usr/bin/env python3
"""Conservative, dependency-free static checks for 1C 7.7 (not its compiler)."""
from __future__ import annotations

import argparse
from collections import deque
import contextlib
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
import json
from importlib.resources import files
import os
from pathlib import Path
import re
import struct
import sys
import zlib

from .catalog77 import load_packaged
from .ert_module import (DIALOG_STREAM, CompoundFile, ErtError, decode_dialog, decode_source_bytes,
                         dialog_controls, parse_dialog)
from .moxcel77 import area_names, form_table, worksheets
from .report77 import BLOCKED, FAILED, PASSED, exit_code

VERSION = '0.14.0'
LIMITATIONS = [
    'Частичный разбор языка; отсутствие диагностик не означает успешную компиляцию 1С.',
    'Имена встроенных функций и методов — из каталога платформы 7.70.027; неизвестные вызовы '
    'по умолчанию — предупреждения.',
    'Типы, методы конфигурации, COM и внешних компонент, динамически исполняемый код не проверяются.',
    'Объявление переменных (L7711) проверяется только в модуле с известным контекстом: ERT, --dialog, '
    'формы, модули документов и глобальный модуль 1Cv7.MD (кроме форм операций, проводок и плана счетов). '
    'Ошибка — когда известен и глобальный модуль конфигурации (модули самого 1Cv7.MD, --globals 1Cv7.MD); '
    'иначе предупреждение: глобальные имена неизвестной конфигурации не проверены.',
    'Имена объектов метаданных (L7712, L7713) проверяются только с метаданными базы: --metadata или '
    'модули самого 1Cv7.MD; имена форм, тексты запросов и строки вне аргументов функций — нет.',
    'Реквизиты (L7714) проверяются только у объекта, который переменная получает из '
    'СоздатьОбъект("Справочник|Документ|Регистр.<Вид>"), у локальных копий таких объектов, '
    'у реквизитов объекта в его модуле 1Cv7.MD '
    'и далее по ссылочным реквизитам; реквизиты значений неизвестного типа — нет.',
    'Внутри Если, условие которого проверяет имя через Метаданные, L7712-L7714 об этом имени молчат; '
    'проверка, сохранённая в переменную или с выходом из процедуры, не распознаётся.',
    'Доступность известных встроенных функций в конкретном контексте модуля не проверяется.',
    'Для известного текста Запрос.Выполнить проверяется пустой источник после = (L7725). '
    'Динамический текст, остальной язык запросов, проводки и корректность бухгалтерского учета не проверяются.',
    'L7724 предупреждает о чтении локальной переменной после условного присваивания. '
    'Равносильность условий в разных операторах Если не устанавливается.',
]
# Confirmed on 7.70.027 (docs/tasks/005-kudir-rules-acceptance.md): the 1C 7.7 module
# compiler accepts much longer lines; the Configurator refused a 590-character one.
LINE_LIMIT = 500
# A token after these starts a statement, so "Имя =" there is an assignment.
STATEMENT_START = {'тогда', 'then', 'иначе', 'else', 'цикл', 'do', 'попытка', 'try',
                   'исключение', 'except'}
CYRILLIC = re.compile('[А-Яа-яЁё]')
KEYWORDS = set('если if тогда then иначе else иначеесли elsif elseif конецесли endif '
               'пока while для for по to цикл do конеццикла enddo '
               'попытка try исключение except конецпопытки endtry '
               'процедура procedure функция function конецпроцедуры endprocedure '
               'конецфункции endfunction далее forward экспорт export '
               'знач val перем var и and или or не not возврат return '
               'прервать break продолжить continue перейти goto'.split())
DECL = {'процедура': 'procedure', 'procedure': 'procedure',
        'функция': 'function', 'function': 'function'}
CLOSE = {'конецпроцедуры': 'procedure', 'endprocedure': 'procedure',
         'конецфункции': 'function', 'endfunction': 'function',
         'конецесли': 'if', 'endif': 'if', 'конеццикла': 'loop',
         'enddo': 'loop', 'конецпопытки': 'try', 'endtry': 'try'}
KNOWN8 = {
    'обработкапрерыванияпользователя': 'ОбработкаПрерыванияПользователя',
    'userinterruptprocessing': 'UserInterruptProcessing',
    'значениезаполнено': 'ЗначениеЗаполнено', 'valueisfilled': 'ValueIsFilled',
    'типзнч': 'ТипЗнч', 'typeof': 'TypeOf',
    'получитьимявременногофайла': 'ПолучитьИмяВременногоФайла',
    'gettempfilename': 'GetTempFileName',
    'стрсоединить': 'СтрСоединить', 'strconcat': 'StrConcat',
    'стрразделить': 'СтрРазделить', 'strsplit': 'StrSplit',
    'числопрописью': 'ЧислоПрописью', 'numberinwords': 'NumberInWords',
    'год': 'Год', 'year': 'Year', 'месяц': 'Месяц', 'month': 'Month',
    'день': 'День', 'day': 'Day',
}
# Task 018: global attributes naming configuration objects -> classes of metadata77.
GLOBAL_OBJECTS = {'константа': 'Константа', 'перечисление': 'Перечисление', 'видысубконто': 'ВидСубконто',
                  'планысчетов': 'ПланСчетов'}
# Functions whose parameters take a type name or an object descriptor (syntax helper 7.70.027)
# and what 7.70.027 does with a kind the base lacks (task 018 probes); English names come
# from the catalog.
_LOST = '1С 7.7 ошибки не даёт: тип останется без вида (например, любой справочник)'
_LOST_UNPROBED = _LOST + ' — так ведут себя НоваяКолонка и ПолучитьПустоеЗначение; эта функция нативно не проверялась'
TYPE_FUNCTIONS = {
    'СоздатьОбъект': '1С 7.7 загружает модуль, исполнение строки прерывает «Неудачная попытка создания объекта»',
    'ОткрытьФорму': '1С 7.7 загружает модуль, исполнение строки прерывает «Неверно указан вид» '
                    '(«Неверный вид справочника», «Неверный вид журнала»)',
    'ОткрытьФормуМодально': '1С 7.7 загружает модуль, исполнение строки прерывает «Неверно указан вид»',
    'ОткрытьПодбор': '1С 7.7 загружает модуль, исполнение строки прерывает «Неверный вид справочника»',
    'ПолучитьПустоеЗначение': _LOST, 'НоваяКолонка': _LOST, 'ВставитьКолонку': _LOST,
    'УстановитьПараметрыКолонки': _LOST,
    'ПравоДоступа': '1С 7.7 ошибки не даёт: право проверяется для объекта, которого нет',
    'НазначитьТип': _LOST_UNPROBED, 'ВвестиЗначение': _LOST_UNPROBED, 'УстановитьРеквизитСправочника': _LOST_UNPROBED,
}
# "Type." of such a string -> classes its kind may belong to; "Журнал.<вид документа>" opens
# the journal of that kind, "Журнал.Подчиненные" the subordinate documents.
TYPE_PREFIXES = {'справочник': ('Справочник',), 'элемент': ('Справочник',), 'документ': ('Документ',),
                 'журнал': ('Журнал', 'Документ'), 'перечисление': ('Перечисление',), 'счет': ('ПланСчетов',),
                 'плансчетов': ('ПланСчетов',), 'регистр': ('Регистр',), 'отчет': ('Отчет',),
                 'обработка': ('Обработка',)}
TYPE_STRING = re.compile(r'"([A-Za-zА-Яа-яЁё]+)\.([A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*)([.#][^"]*)?"\Z')
# Task 019: objects СоздатьОбъект("<Тип>.<Вид>") makes whose attributes lint follows; the
# catalog's "<Класс>/Атрибуты" are the attributes every object of the class has.
OBJECT_CLASSES = {'справочник': 'Справочник', 'документ': 'Документ', 'регистр': 'Регистр'}
ATTRIBUTE_CLASSES = set(OBJECT_CLASSES.values())
# Task 020: catalog folders of the attributes a module of an object reads bare, by its class.
CONTEXT_ATTRIBUTES = {'Справочник': 'Справочник/Атрибуты', 'Документ': 'Документ/Атрибуты',
                      'Регистр': 'Регистр/Атрибуты', 'Журнал': 'Документ/Модуль формы журнала документов/Атрибуты'}
# The form's table attribute: readable in a form that lists worksheets, not in one without (task 020).
FORM_TABLE = {'таблица', 'table'}
# 1Cv7.MD forms whose context (an operation, its entries, a chart of accounts) lint does not model.
UNMODELLED_FORMS = {'Operation', 'OperationList', 'ProvList', 'AccountChart', 'AccountChartList'}
# Метаданные.<Класс>("Имя") in a condition of Если guards an object; .<Член>("Имя") after it, or
# Метаданные.ОбщийРеквизитДокумента("Имя"), an attribute or an enumeration value.
GUARD_CLASSES = {name.casefold(): name for name in ('Константа', 'Справочник', 'Документ', 'Перечисление', 'Регистр',
                                                    'Отчет', 'Обработка', 'Журнал', 'ПланСчетов', 'ВидСубконто')}
GUARD_MEMBERS = {'реквизит', 'реквизитшапки', 'реквизиттабличнойчасти', 'измерение', 'ресурс', 'значение'}
GUARD_GENERAL = 'общийреквизитдокумента'
NAME_STRING = re.compile(r'"([A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*)"\Z')
STATEMENT_END = {'конецесли', 'endif', 'иначе', 'else', 'иначеесли', 'elsif', 'elseif', 'конеццикла', 'enddo',
                 'конецпопытки', 'endtry', 'исключение', 'except', 'конецпроцедуры', 'endprocedure',
                 'конецфункции', 'endfunction'}
IF = {'если', 'if'}
ELSIF = {'иначеесли', 'elsif', 'elseif'}
ELSE = {'иначе', 'else'}
THEN = {'тогда', 'then'}
WHILE = {'пока', 'while'}
DO = {'цикл', 'do'}
CONDITIONAL = IF | ELSIF | WHILE
CONNECTIVES = {'и', 'and', 'или', 'or'}
LOGICAL_OPERATORS = CONNECTIVES | {'не', 'not'}
CONDITION_BOUNDARIES = STATEMENT_START | STATEMENT_END | CONDITIONAL | DECL.keys() | {
    'для', 'for', 'возврат', 'return', 'прервать', 'break', 'продолжить', 'continue',
    'перейти', 'goto', 'перем', 'var',
}
RETURN = {'возврат', 'return'}
STATEMENT_OPENERS = IF | WHILE | RETURN | {
    'для', 'for', 'попытка', 'try', 'прервать', 'break', 'продолжить', 'continue', 'перейти', 'goto',
}
ARITHMETIC = {'+', '-', '*', '/', '%'}
EXPRESSION_OPERATORS = ARITHMETIC | {'=', '<', '>'}
TYPE_NAME = {'типзначениястр', 'valuetypestr'}
CHANGE_CASE = {'врег', 'нрег', 'upper', 'lower'}


@dataclass
class Diagnostic:
    path: str
    module: str
    line: int
    column: int
    rule: str
    severity: str
    message: str


@dataclass(frozen=True, order=True)
class AttributeSite:
    """A source position resolved by the L7714 type and scope checks."""
    path: str
    module: str
    line: int
    column: int
    procedure: str | None
    expression: str


@dataclass
class Token:
    kind: str
    text: str
    line: int
    column: int

    @property
    def key(self):
        return self.text.casefold()


@dataclass
class Symbol:
    name: str
    token: Token
    kind: str
    # True means the parameter has a default value.
    optional: list[bool]
    exported: bool = False
    forward: bool = False
    params: list[Token] = field(default_factory=list)


@dataclass
class Source:
    path: str
    module: str
    text: str
    is_global: bool = False
    # Identifiers of the form dialog (casefolded); None: the form context is unknown.
    dialog: frozenset[str] | None = None
    # metadata77.Metadata of the base the module runs on (L7712-L7714); None: unknown.
    metadata: object | None = None
    # (class, kind) of the object whose form or module this 1Cv7.MD module is (task 020); None: no object.
    owner: tuple[str, str] | None = None


@dataclass
class Parsed:
    source: Source
    tokens: list[Token]
    diagnostics: list[Diagnostic]
    pairs: dict[int, int] = field(default_factory=dict)
    symbols: dict[str, Symbol] = field(default_factory=dict)
    declarations: dict[int, tuple[int, Symbol]] = field(default_factory=dict)
    header_tokens: set[int] = field(default_factory=set)
    recovered_statement_starts: set[int] = field(default_factory=set)
    standalone_calls: set[int] = field(default_factory=set)
    # Findings of L7712-L7714 left out under a Метаданные check; attributes L7714 compared (task 019).
    guarded: int = 0
    attributes_checked: int = 0
    _guards: list | None = None

    def report(self, token, rule, message, severity='error'):
        self.diagnostics.append(Diagnostic(self.source.path, self.source.module,
                                           token.line, token.column, rule, severity, message))

    def starts_statement(self, index: int, previous: Token | None) -> bool:
        return (index in self.recovered_statement_starts or previous is None
                or previous.text in (';', ':') or previous.kind == 'id' and previous.key in STATEMENT_START)

    def is_guarded(self, index, keys):
        """Whether the token is inside an Если whose condition checks one of these names in Метаданные."""
        if self._guards is None:
            self._guards = metadata_guards(self.tokens)
        if any(start <= index <= end and guards & keys for start, end, guards in self._guards):
            self.guarded += 1
            return True
        return False


def lex(source: Source) -> tuple[list[Token], list[Diagnostic]]:
    """Keep source positions; comments and string contents can never become calls."""
    text = source.text.replace('\r\n', '\n').replace('\r', '\n')
    tokens, diagnostics = [], []
    i, line, column = 0, 1, 1

    def advance(end):
        nonlocal i, line, column
        chunk = text[i:end]
        count = chunk.count('\n')
        if count:
            line += count
            column = len(chunk.rsplit('\n', 1)[1]) + 1
        else:
            column += len(chunk)
        i = end

    while i < len(text):
        char = text[i]
        if char.isspace() or char == '\ufeff':
            advance(i + 1)
            continue
        if text.startswith('//', i):
            end = text.find('\n', i)
            advance(len(text) if end < 0 else end)
            continue
        if char == '#' or char == '&' and not text[text.rfind('\n', 0, i) + 1:i].strip():
            end = text.find('\n', i)
            end = len(text) if end < 0 else end
            diagnostics.append(Diagnostic(source.path, source.module, line, column,
                               'L7707', 'warning', 'Директива/аннотация не разбирается в профиле 7.7.'))
            advance(end)
            continue
        start, start_line, start_column = i, line, column
        if char == '"':
            end, closed = i + 1, False
            while end < len(text):
                if text[end] == '"':
                    if end + 1 < len(text) and text[end + 1] == '"':
                        end += 2
                        continue
                    end += 1
                    closed = True
                    break
                if text[end] == '\n':
                    nxt = end + 1
                    # Blank/comment-only lines may separate | continuations in 7.7.
                    while nxt < len(text):
                        if text[nxt] in ' \t\n':
                            nxt += 1
                        elif text.startswith('//', nxt):
                            newline = text.find('\n', nxt)
                            nxt = len(text) if newline < 0 else newline + 1
                        else:
                            break
                    if nxt >= len(text) or text[nxt] != '|':
                        break
                    end = nxt + 1
                    continue
                end += 1
            if not closed:
                diagnostics.append(Diagnostic(source.path, source.module, start_line,
                                   start_column, 'L7701', 'error', 'Незакрытая строка.'))
            tokens.append(Token('string', text[start:end], start_line, start_column))
            advance(end)
            continue
        # A date literal '01.01.2000' (task 020: 'ОК' in Торговля+Склад is one too, not a name).
        close = -1
        if char == "'":
            line_end = text.find('\n', i)
            close = text.find("'", i + 1, len(text) if line_end < 0 else line_end)
        if close > 0:
            tokens.append(Token('date', text[start:close + 1], start_line, start_column))
            advance(close + 1)
            continue
        if char.isalpha() or char == '_':
            end = i + 1
            while end < len(text) and (text[end].isalnum() or text[end] == '_'):
                end += 1
            kind = 'id'
        elif char.isdigit():
            end = i + 1
            while end < len(text) and (text[end].isdigit() or text[end] == '.'):
                end += 1
            kind = 'number'
        else:
            end, kind = i + 1, 'punct'
        tokens.append(Token(kind, text[start:end], start_line, start_column))
        advance(end)
    return tokens, diagnostics


def split_arguments(tokens: list[Token], start: int, end: int) -> list[list[Token]]:
    if start == end:
        return []
    parts, part, depth = [], [], 0
    for token in tokens[start:end]:
        if token.kind == 'punct' and token.text in ('(', '['):
            depth += 1
        elif token.kind == 'punct' and token.text in (')', ']'):
            depth -= 1
        if token.kind == 'punct' and token.text == ',' and depth == 0:
            parts.append(part)
            part = []
        else:
            part.append(token)
    parts.append(part)
    return parts


@dataclass
class _ConditionLevel:
    closing: str
    operand_start: int
    has_logical_operator: bool = False
    comparison: Token | None = None
    operands: list[Token] = field(default_factory=list)

    def end_operand(self, parsed: Parsed, end: int):
        if self.comparison is not None:
            self.operands.append(self.comparison)
            self.comparison = None
        else:
            start, stop = _ungroup(parsed, self.operand_start, end)
            if stop == start + 1:
                token = parsed.tokens[start]
                if token.kind == 'id' and token.key not in KEYWORDS:
                    self.operands.append(token)

    def findings(self, parsed: Parsed, end: int) -> list[Token]:
        if not self.has_logical_operator:
            return []
        self.end_operand(parsed, end)
        return self.operands


def _invalid_logical_operands(parsed: Parsed, start: int, end: int) -> list[Token]:
    """Find bare flags and ungrouped comparisons in the same logical expression/argument."""
    tokens = parsed.tokens
    levels = [_ConditionLevel('', start)]
    findings = []
    for index in range(start, end):
        token = tokens[index]
        level = levels[-1]
        text = token.text
        if text in ('(', '['):
            levels.append(_ConditionLevel(')' if text == '(' else ']', index + 1))
        elif text in (')', ']', ','):
            if text != ',' and text != level.closing:
                return []  # L7702 handles an unmatched delimiter.
            findings.extend(level.findings(parsed, index))
            if text == ',':
                levels[-1] = _ConditionLevel(level.closing, index + 1)
            else:
                levels.pop()
        elif token.kind == 'id' and token.key in LOGICAL_OPERATORS and tokens[index - 1].text != '.':
            if token.key in CONNECTIVES:
                level.end_operand(parsed, index)
            level.has_logical_operator = True
            level.operand_start = index + 1
        elif text in ('=', '<', '>') and level.comparison is None:
            # The lexer emits two punctuation tokens for <=, >= and <>.
            level.comparison = token
    if len(levels) != 1:
        return []
    findings.extend(levels[0].findings(parsed, end))
    return findings


def _check_condition_headers(parsed: Parsed):
    """Check header syntax (L7715) and operands of И, ИЛИ and НЕ (L7717)."""
    tokens = parsed.tokens
    head = None

    def missing_then(index):
        token = tokens[index]
        parsed.report(token, 'L7715', f'После условия {token.text} ожидается Тогда (Then).')

    for index, token in enumerate(tokens):
        key = token.key if token.kind == 'id' and (not index or tokens[index-1].text != '.') else ''
        if head is not None:
            while_header = tokens[head].key in WHILE
            if key in (DO if while_header else THEN):
                condition = tokens[head + 1:index]
                if not any(
                    part.kind in ('id', 'number', 'string', 'date')
                    and (part.key not in LOGICAL_OPERATORS or (offset and condition[offset-1].text == '.'))
                    for offset, part in enumerate(condition)
                ):
                    parsed.report(token, 'L7715', f'Перед {token.text} ожидается условие.')
                else:
                    for operand in _invalid_logical_operands(parsed, head + 1, index):
                        if operand.kind == 'id':
                            message = ('Для И, ИЛИ и НЕ требуется логическое выражение. '
                                       f'Для числового флага используйте ({operand.text} <> 0).')
                        else:
                            message = 'Заключите сравнение в круглые скобки при использовании И, ИЛИ или НЕ.'
                        parsed.report(operand, 'L7717', message)
                head = None
                continue
            # Line endings and comments do not terminate a condition.
            if token.text == ';' or key in CONDITION_BOUNDARIES:
                if while_header:
                    parsed.report(tokens[head], 'L7723', 'После условия Пока ожидается Цикл (Do).')
                else:
                    missing_then(head)
                head = None

        if index in parsed.header_tokens:
            continue
        if key in THEN:
            parsed.report(token, 'L7715', f'{token.text} вне заголовка Если или ИначеЕсли.')
        elif key in CONDITIONAL:
            head = index

    if head is not None:
        if tokens[head].key in WHILE:
            parsed.report(tokens[head], 'L7723', 'После условия Пока ожидается Цикл (Do).')
        else:
            missing_then(head)


def _check_control_syntax(parsed: Parsed):
    """Check bounded expressions, counted-loop headers and procedure-local labels."""
    tokens = parsed.tokens
    for begin, end, _ in scopes(parsed):
        labels, jumps = set(), []
        for i in range(begin, end):
            t = tokens[i]
            if i in parsed.header_tokens or i > begin and tokens[i - 1].text == '.':
                continue
            prev = tokens[i - 1] if i > begin else None
            if t.text in ARITHMETIC and prev and prev.text in ARITHMETIC:
                parsed.report(t, 'L7723', 'Между арифметическими операторами ожидается операнд.')
            elif t.key in THEN | DO and prev and prev.text in EXPRESSION_OPERATORS:
                parsed.report(prev, 'L7723', f'Перед {t.text} ожидается операнд.')
            elif t.key in ('для', 'for'):
                j = i + 1
                while j < end and tokens[j].text != ';':
                    if tokens[j].key in CONDITION_BOUNDARIES and tokens[j-1].text != '.':
                        break
                    j = parsed.pairs.get(j, j) + 1
                if j == end or tokens[j].key not in DO:
                    parsed.report(t, 'L7723', 'Заголовок Для должен заканчиваться Цикл (Do).')
                    continue
                head = tokens[i + 1:j]
                divider = next((k for k, part in enumerate(head) if part.key in ('по', 'to')
                                and k and head[k-1].text != '.'), None)
                if (len(head) < 2 or head[0].kind != 'id' or head[1].text != '='
                        or divider is None):
                    parsed.report(t, 'L7723', 'Ожидается Для <счётчик> = <начало> По <конец> Цикл.')
                elif divider == 2 or divider == len(head) - 1:
                    parsed.report(head[divider], 'L7723', 'По разделяет два выражения границ цикла.')
            elif t.key in ('перейти', 'goto'):
                if i + 2 < end and tokens[i+1].text == '~' and tokens[i+2].kind == 'id':
                    jumps.append(tokens[i+2])
                else:
                    parsed.report(t, 'L7723', 'После Перейти ожидается ~ИмяМетки.')
            elif (t.text == '~' and i + 2 < end and tokens[i+1].kind == 'id'
                  and tokens[i+2].text == ':'):
                name = tokens[i+1]
                if name.key in labels:
                    parsed.report(name, 'L7723', f'Метка ~{name.text} уже определена.')
                labels.add(name.key)
        for name in jumps:
            if name.key not in labels:
                parsed.report(name, 'L7723', f'Метка ~{name.text} не определена в этой подпрограмме.')


def _statement_head(parsed: Parsed, start: int) -> tuple[str | None, int]:
    """Recognize assignment, return or call. The index starts the RHS or follows the call."""
    tokens = parsed.tokens
    token = tokens[start]
    if token.kind != 'id':
        return None, start
    if token.key in RETURN:
        return 'return', start + 1
    if token.key in KEYWORDS:
        return None, start

    index = start + 1
    called = False
    while index < len(tokens):
        part = tokens[index].text
        if part == '.' and index + 1 < len(tokens) and tokens[index + 1].kind == 'id':
            index += 2
        elif part in ('[', '(') and index in parsed.pairs:
            called |= part == '('
            index = parsed.pairs[index] + 1
        else:
            break
    if index < len(tokens) and tokens[index].text == '=':
        return 'assignment', index + 1
    if called:
        return 'call', index
    return None, start


def _check_return_comparison(parsed: Parsed, start: int, end: int):
    """7.70.027 rejects a comparison as a value, even inside grouping parentheses.

    Only the first argument of ?() is a condition. Skip it, including any
    nested calls. Check both result expressions and any outer comparison.
    """
    tokens = parsed.tokens
    i = start
    while i + 1 < end:
        token = tokens[i]
        if token.text == '?' and tokens[i + 1].text == '(' and i + 1 in parsed.pairs:
            close = parsed.pairs[i + 1]
            i += 2
            while i < close and tokens[i].text != ',':
                i = parsed.pairs.get(i, i) + 1
            i += 1
            continue
        if i > start and token.text in ('=', '<', '>'):
            op = token.text
            if op + tokens[i + 1].text in ('<>', '<=', '>='):
                op += tokens[i + 1].text
            parsed.report(token, 'L7726', f'Сравнение {op} нельзя вернуть как значение в 1С 7.7. '
                          'Проверьте условие в Если и верните 1 или 0.')
            return
        i += 1


def _check_statement_expressions(parsed: Parsed):
    """L7718/L7719/L7726: expression tails, adjacent statements and return values."""
    tokens = parsed.tokens
    unclosed_strings = {(d.line, d.column) for d in parsed.diagnostics if d.rule == 'L7701'}
    kind, value_start = None, 0
    at_start = True
    index = 0

    def member(at):
        return at > 0 and tokens[at - 1].text == '.'

    def check_tail(at):
        last = tokens[at - 1]
        if (last.text in EXPRESSION_OPERATORS
                or last.key in LOGICAL_OPERATORS and not member(at - 1)):
            parsed.report(last, 'L7718', f'После оператора {last.text} ожидается операнд.')

    def finish(at):
        if kind not in ('assignment', 'return'):
            return
        if kind == 'assignment' and at == value_start:
            parsed.report(tokens[at - 1], 'L7718', 'После знака = ожидается выражение.')
        elif at > value_start:
            check_tail(at)
            if kind == 'return':
                _check_return_comparison(parsed, value_start, at)

    while index < len(tokens):
        token = tokens[index]
        if index in parsed.header_tokens:
            kind, at_start = None, True
            index += 1
            continue
        if token.kind == 'string' and (token.line, token.column) in unclosed_strings:
            kind, at_start = None, True
            index += 1
            continue

        key = token.key if token.kind == 'id' and not member(index) else ''
        opens = key in STATEMENT_OPENERS
        delimiter = token.text in (';', ':') or key in STATEMENT_START or key in STATEMENT_END
        if kind is not None and key:
            prev = tokens[index - 1]
            ends_value = (prev.kind in ('number', 'string', 'date') or prev.text in (')', ']')
                          or prev.kind == 'id' and (prev.key not in KEYWORDS or member(index - 1)))
            complete = index == value_start if kind == 'call' else index > value_start and ends_value
            if complete and (opens or _statement_head(parsed, index)[0] is not None):
                finish(index)
                lines = prev.text.split('\n')
                column = (prev.column if len(lines) == 1 else 1) + len(lines[-1])
                separator = Token('punct', ';', prev.line + len(lines) - 1, column)
                parsed.report(separator, 'L7719', 'Между операторами пропущен символ «;».')
                parsed.recovered_statement_starts.add(index)
                kind, at_start = None, True
            elif opens:
                finish(index)
                kind, at_start = None, True
        if delimiter:
            finish(index)
            kind, at_start = None, key not in ELSIF
        elif at_start:
            kind, value_start = _statement_head(parsed, index)
            if kind == 'call' and parsed.pairs.get(index + 1) == value_start - 1:
                parsed.standalone_calls.add(index)
            at_start = False

        if token.text in ('(', '['):
            end = parsed.pairs.get(index)
            if end is not None:
                if kind == 'call' or (kind is not None and index >= value_start):
                    for close in range(index + 1, end + 1):
                        if tokens[close].text in (')', ']', ','):
                            check_tail(close)
                index = end + 1
                continue
            kind = None  # L7702 reports the unmatched bracket.
        index += 1
    finish(index)


@dataclass
class _Block:
    kind: str
    token: Token
    seen_else: bool = False


def parse(source: Source) -> Parsed:
    tokens, diagnostics = lex(source)
    result = Parsed(source, tokens, diagnostics)
    stack = []
    for i, token in enumerate(tokens):
        if token.kind != 'punct':
            continue
        if token.text == ';':
            # A bracket pair cannot cross statements, even on a malformed input.
            for opening in stack:
                result.report(tokens[opening], 'L7702', f'Не закрыта скобка {tokens[opening].text}.')
            stack.clear()
        elif token.text in ('(', '['):
            stack.append(i)
        elif token.text in (')', ']'):
            expected = '(' if token.text == ')' else '['
            if not stack or tokens[stack[-1]].text != expected:
                result.report(token, 'L7702', f'Лишняя или несогласованная скобка {token.text}.')
            else:
                opening = stack.pop()
                result.pairs[opening] = i
    for i in stack:
        result.report(tokens[i], 'L7702', f'Не закрыта скобка {tokens[i].text}.')

    forwards = {}
    definitions = {}
    for i, token in enumerate(tokens):
        if token.kind != 'id' or token.key not in DECL or (i and tokens[i-1].text == '.'):
            continue
        if i + 2 >= len(tokens) or tokens[i+1].kind != 'id' or tokens[i+2].text != '(':
            result.report(token, 'L7703', 'Ожидалось имя процедуры/функции и список параметров.')
            continue
        end = result.pairs.get(i+2)
        if end is None:
            continue
        name = tokens[i+1]
        parts = split_arguments(tokens, i+3, end)
        optional = [any(t.text == '=' for t in part) for part in parts]
        params = [([t for t in (part[:[t.text for t in part].index('=')] if any(t.text == '=' for t in part)
                                else part) if t.kind == 'id'] or [None])[-1] for part in parts]
        last = end + 1
        flags = set()
        # "Экспорт = 1;" opening the body is an assignment, not a header flag.
        while (last < len(tokens) and tokens[last].key in ('экспорт', 'export', 'далее', 'forward')
               and (last + 1 == len(tokens) or tokens[last+1].text != '=')):
            flags.add(tokens[last].key)
            last += 1
        symbol = Symbol(name.text, name, DECL[token.key], optional,
                        bool(flags & {'экспорт', 'export'}), bool(flags & {'далее', 'forward'}),
                        [param for param in params if param is not None])
        result.header_tokens.update(range(i, last))
        result.declarations[i] = (last, symbol)
        target = forwards if symbol.forward else definitions
        if name.key in target:
            result.report(name, 'L7703', f'Повторное объявление {name.text}.')
        target[name.key] = symbol
    for key, symbol in forwards.items():
        definition = definitions.get(key)
        if definition is None:
            result.report(symbol.token, 'L7703', f'{symbol.name}: объявление «Далее» без реализации.')
        elif symbol.kind != definition.kind or len(symbol.optional) != len(definition.optional):
            result.report(definition.token, 'L7703', f'{symbol.name}: реализация не совпадает с объявлением «Далее».')
    result.symbols = {**forwards, **definitions}

    blocks = []
    for i, token in enumerate(tokens):
        if i in result.declarations:
            _, symbol = result.declarations[i]
            if not symbol.forward:
                if blocks:
                    result.report(token, 'L7703', 'Объявление процедуры/функции внутри незакрытого блока.')
                blocks.append(_Block(symbol.kind, token))
            continue
        if i in result.header_tokens or token.kind != 'id' or (i and tokens[i-1].text == '.'):
            continue
        key = token.key
        if key in IF:
            blocks.append(_Block('if', token))
        elif key in WHILE or key in ('для', 'for'):
            blocks.append(_Block('loop', token))
        elif key in DO and (not blocks or blocks[-1].kind != 'loop'):
            result.report(token, 'L7723', f'{token.text} вне заголовка цикла.')
        elif key in ('попытка', 'try'):
            blocks.append(_Block('try', token))
        elif key in CLOSE:
            expected = CLOSE[key]
            if not blocks or blocks[-1].kind != expected:
                result.report(token, 'L7703', f'{token.text}: нет соответствующего открытого блока.')
            else:
                blocks.pop()
        elif key in ELSE or key in ELSIF:
            if not blocks or blocks[-1].kind != 'if':
                result.report(token, 'L7703', f'{token.text} вне блока Если.')
            else:
                block = blocks[-1]
                if block.seen_else:
                    result.report(token, 'L7716', f'Ветвь {token.text} после Иначе в том же блоке Если.')
                if key in ELSE:
                    block.seen_else = True
        elif key in ('исключение', 'except'):
            if not blocks or blocks[-1].kind != 'try':
                result.report(token, 'L7703', f'{token.text} вне блока Попытка.')
        elif key in ('прервать', 'break', 'продолжить', 'continue'):
            if not any(block.kind == 'loop' for block in blocks):
                result.report(token, 'L7703', f'{token.text} вне цикла.')
        elif key in RETURN and blocks:
            following = tokens[i+1] if i+1 < len(tokens) else None
            has_value = following is not None and following.text != ';' and following.key not in STATEMENT_END
            if blocks[0].kind == 'procedure' and has_value:
                result.report(token, 'L7722', 'Процедура не может возвращать значение.')
            elif blocks[0].kind == 'function' and not has_value:
                result.report(token, 'L7722', 'В операторе Возврат функции ожидается выражение.')
        elif (key in ('новый', 'new') and i+1 < len(tokens)
              and tokens[i+1].kind == 'id' and tokens[i+1].key not in KEYWORDS):
            result.report(token, 'L7707', 'Оператор Новый относится к 8.x; в 7.7 используется СоздатьОбъект().')
    for block in blocks:
        result.report(block.token, 'L7703', f'Не закрыт блок {block.token.text} ({block.kind}).')
    _check_condition_headers(result)
    _check_statement_expressions(result)
    _check_control_syntax(result)
    return result


@dataclass(frozen=True)
class BuiltinSignature:
    counts: tuple[int, ...]
    variadic: bool
    procedure: bool

    def accepts(self, count: int) -> bool:
        return count >= self.counts[0] if self.variadic else count in self.counts

    def expectation(self) -> str:
        if self.variadic:
            return f'не меньше {self.counts[0]}'
        if len(self.counts) > 2 and self.counts[-1] - self.counts[0] + 1 == len(self.counts):
            return f'от {self.counts[0]} до {self.counts[-1]}'
        return ' или '.join(map(str, self.counts))


def _builtin_signatures(items: list[dict]) -> dict[str, BuiltinSignature]:
    corrections = json.loads(files('harness77').joinpath('lint77-signatures.json').read_text(encoding='utf-8'))
    counts_by_name, english = {}, {}
    for item in items:
        if item['kind'] == 'global_function' and item.get('params'):
            # The catalog records the conditional function "?" by title only.
            name = item['name_ru'] or item['title_ru']
            counts_by_name.setdefault(name, set()).update(item['params'])
            english[name] = item['name_en']
    english.update(corrections['english_overrides'])
    result = {}
    for name, counts in counts_by_name.items():
        counts = corrections['arity_overrides'].get(name, counts)
        fixed = tuple(sorted(n for n in counts if n is not None))
        if fixed:
            signature = BuiltinSignature(fixed, None in counts, name in corrections['procedures'])
            for alias in (name, english[name]):
                if alias:
                    result[alias.casefold()] = signature
    return result


def is_unqualified_call(parsed: Parsed, index: int) -> bool:
    tokens = parsed.tokens
    token = tokens[index]
    return ((token.kind == 'id' or token.text == '?') and token.key not in KEYWORDS
            and index not in parsed.header_tokens and index + 1 < len(tokens)
            and tokens[index + 1].text == '(' and (index == 0 or tokens[index - 1].text != '.'))


def check_calls(parsed: Parsed, globals_: dict[str, Symbol], builtins: set[str], strict=False):
    tokens = parsed.tokens
    visible = {**globals_, **parsed.symbols}
    catalog = load_catalog()
    for i, token in enumerate(tokens[:-1]):
        if not is_unqualified_call(parsed, i):
            continue
        symbol = visible.get(token.key)
        signature = catalog.builtin_signatures.get(token.key)
        if symbol or signature:
            end = parsed.pairs.get(i+1)
            if end is None:
                continue
            args = split_arguments(tokens, i+2, end)
            if symbol:
                # User subroutines can take empty positional slots F(, X).
                missing = [n+1 for n, optional in enumerate(symbol.optional)
                           if not optional and n >= len(args)]
                if len(args) > len(symbol.optional) or missing:
                    detail = f'; отсутствуют обязательные аргументы {missing}' if missing else ''
                    parsed.report(token, 'L7705', f'{token.text}: передано {len(args)}, параметров '
                                  f'{len(symbol.optional)}{detail}.')
                procedure = symbol.kind == 'procedure'
            else:
                if not signature.accepts(len(args)):
                    parsed.report(token, 'L7721', f'{token.text}: передано аргументов {len(args)}, '
                                  f'допустимо {signature.expectation()}.')
                elif (token.key in catalog.reserved or token.text == '?') and not all(args):
                    parsed.report(token, 'L7721', f'{token.text}: в пустой позиции аргумента требуется выражение.')
                procedure = signature.procedure
            if procedure and i not in parsed.standalone_calls:
                parsed.report(token, 'L7722', f'Процедура {token.text} вызывается как функция.')
        elif token.key in builtins:
            continue
        elif token.key in KNOWN8:
            parsed.report(token, 'L7706', f'{token.text} — API 8.x; в 7.7 нужна собственная '
                          'процедура или реализация для 7.7. Доступное объявление не найдено.')
        else:
            parsed.report(token, 'L7704', f'Не разрешён вызов {token.text}: нет объявления в модуле, '
                          'переданных глобальных модулях или словаре 7.7. Возможен неполный контекст.',
                          'error' if strict else 'warning')


@dataclass
class Catalog:
    """Names from the packaged platform catalog (catalog77.json), casefolded."""
    reserved: set[str]
    calls: set[str]
    # Readable without declaration: probed global names and the form context.
    readable: set[str]
    # Largest parameter count of a Cyrillic method name; None: variadic signature.
    method_limits: dict[str, int | None]
    provenance: dict
    # Casefolded Russian and English names of TYPE_FUNCTIONS -> the Russian name.
    type_functions: dict[str, str] = field(default_factory=dict)
    # Attributes every object of a class has (Код, НомерДок…), casefolded: class -> names.
    object_attributes: dict[str, set[str]] = field(default_factory=dict)
    # TYPE_FUNCTIONS that are only global functions: X.СоздатьОбъект(…) is another base's (V77.CreateObject).
    global_type_functions: set[str] = field(default_factory=set)
    builtin_signatures: dict[str, BuiltinSignature] = field(default_factory=dict)


_CATALOG: Catalog | None = None


def load_catalog() -> Catalog:
    global _CATALOG
    if _CATALOG is None:
        data = load_packaged()
        globals_ = json.loads(files('harness77').joinpath('lint77-globals.json').read_text(encoding='utf-8'))
        signatures = _builtin_signatures(data['items'])
        calls, readable, limits = set(signatures), {n.casefold() for n in globals_['names']}, {}
        type_functions = {name.casefold(): name for name in TYPE_FUNCTIONS}
        object_attributes = {name: set() for name in CONTEXT_ATTRIBUTES}
        classes = {folder: name for name, folder in CONTEXT_ATTRIBUTES.items()}
        kinds = {}
        for item in data['items']:
            names = [n.casefold() for n in (item['name_ru'], item['name_en']) if n]
            if item['kind'] == 'attribute' and item['folder'] in classes:
                object_attributes[classes[item['folder']]].update(names)
            if item['kind'] in ('global_function', 'method'):
                if item['kind'] == 'method' or not item.get('params'):
                    calls.update(names)
                russian = type_functions.get((item['name_ru'] or '').casefold())
                if russian:
                    type_functions.update(dict.fromkeys(names, russian))
                    kinds.setdefault(russian, set()).add(item['kind'])
            if item['kind'] == 'attribute' and item['folder'].startswith('Контекст формы/') and '/Объект' not in item['folder']:
                # Таблица belongs to a form with tables only (task 020): ert_dialog adds it there.
                readable.update(set(names) - FORM_TABLE)
            name = item['name_ru']
            if item['kind'] == 'method' and name and CYRILLIC.search(name):
                key, limit = name.casefold(), item['max_params']
                limits[key] = None if limit is None or limits.get(key, 0) is None else max(limit, limits.get(key, 0))
        provenance = {'platform_version': data['platform_version'],
                      'sources': [{'name': s['name'], 'sha256': s['sha256']} for s in data['sources']],
                      'globals_evidence': globals_['provenance']['evidence']}
        _CATALOG = Catalog({n.casefold() for n in data['reserved']['names']}, calls, readable, limits, provenance,
                           type_functions, object_attributes,
                           {name for name, found in kinds.items() if found == {'global_function'}},
                           signatures)
    return _CATALOG


def check_method_arity(parsed: Parsed, catalog: Catalog, strict=False):
    """L7709: a known method called with more arguments than any of its signatures."""
    tokens = parsed.tokens
    for i, token in enumerate(tokens[:-1]):
        if (token.kind != 'id' or not i or tokens[i-1].text != '.' or tokens[i+1].text != '('
                or catalog.method_limits.get(token.key) is None):
            continue
        end = parsed.pairs.get(i+1)
        if end is None:
            continue
        count, limit = len(split_arguments(tokens, i+2, end)), catalog.method_limits[token.key]
        if count > limit:
            parsed.report(token, 'L7709', f'{token.text}: передано {count}, в справочнике 7.7 у метода '
                          f'не больше {limit}. Компилятор это не проверяет; при исполнении часть объектов '
                          'отвечает «Слишком много параметров…», другие лишний аргумент игнорируют.',
                          'error' if strict else 'warning')


def check_line_length(parsed: Parsed):
    """L7710: physical lines, CR/LF and BOM excluded, longer than the guard."""
    text = parsed.source.text.lstrip('﻿').replace('\r\n', '\n').replace('\r', '\n')
    for number, line in enumerate(text.split('\n'), 1):
        if len(line) > LINE_LIMIT:
            parsed.diagnostics.append(Diagnostic(
                parsed.source.path, parsed.source.module, number, LINE_LIMIT + 1, 'L7710', 'warning',
                f'Длина строки {len(line)} больше защитного порога {LINE_LIMIT}. В Конфигураторе 7.7 '
                'зафиксирован отказ на строке длиной 590 символов. Разбейте выражение на несколько строк.'))


def check_declarations(parsed: Parsed, catalog: Catalog, known: set[str], strict=False, complete=False):
    """L7708 reserved names declared; L7711 reads of names not declared at that point.

    1C 7.7 declares a local by its first assignment in the text of the procedure;
    a read before it, in another procedure, or in the module body is "Переменная
    не определена". Module and procedure Перем, parameters, loop counters, the form
    dialog, global module exports and the probed global names declare names.
    complete: the configuration's global module is known too, so nothing else declares
    a name and 1C refuses to compile the module (task 022, series 0; the owner's decision
    of 22.10.2026): L7711 is an error.
    """
    tokens, dialog = parsed.tokens, parsed.source.dialog
    # The probed global names belong to one configuration: another may add more.
    severity = 'error' if strict or complete else 'warning'

    def reserved(token, role):
        if token.key in catalog.reserved:
            parsed.report(token, 'L7708', f'{token.text}: ключевое слово или встроенная функция 7.7 '
                          f'не может быть именем {role}.')

    for _, symbol in parsed.declarations.values():
        for param in symbol.params:
            reserved(param, 'параметра')
    module_vars: set[str] = set()

    def walk(start, end, declared):
        reported, prev, i = set(), None, start
        while i < end:
            token = tokens[i]
            if i in parsed.header_tokens:
                prev, i = None, i + 1
                continue
            if token.kind != 'id' or (prev is not None and prev.text in ('.', '~')):
                prev, i = token, i + 1
                continue
            begins = parsed.starts_statement(i, prev)
            following = tokens[i+1] if i + 1 < len(tokens) else None
            if begins and following is not None and following.text == '=':
                # Keywords too: "Не = 1;" and "Возврат = 1;" are rejected declarations in 7.7.
                reserved(token, 'переменной')
                declared.add(token.key)
                prev, i = token, i + 1
                continue
            if token.key in ('перем', 'var') and begins:
                # A name follows Перем or a comma; Экспорт after a name only marks it exported.
                depth, expect_name, i = 0, True, i + 1
                while i < end and tokens[i].text != ';':
                    item = tokens[i]
                    depth += {'[': 1, ']': -1}.get(item.text, 0)
                    if item.text == ',' and not depth:
                        expect_name = True
                    elif item.kind == 'id' and not depth and expect_name:
                        reserved(item, 'переменной')
                        declared.add(item.key)
                        expect_name = False
                    i += 1
                prev = tokens[i] if i < end else None
                i += 1
                continue
            if token.key in ('для', 'for') and following is not None and following.kind == 'id':
                reserved(following, 'счётчика цикла')
                declared.add(following.key)
                prev, i = following, i + 2
                continue
            if token.key in KEYWORDS or (following is not None and following.text == '('):
                pass
            # Reserved names are keywords or intrinsics: Контекст is read legitimately.
            elif (dialog is not None and token.key not in reported and token.key not in declared
                  and token.key not in module_vars and token.key not in dialog and token.key not in known
                  and token.key not in parsed.symbols and token.key not in catalog.reserved):
                reported.add(token.key)
                parsed.report(token, 'L7711', f'Переменная не определена ({token.text}): не параметр, '
                              'не Перем, не присвоена выше в этой процедуре, не реквизит диалога '
                              'и не глобальное имя. '
                              + ('Глобальный модуль конфигурации известен: 1С такой модуль не компилирует.'
                                 if complete and not strict else
                                 'Глобальное имя конфигурации добавьте --allow/--globals.'),
                              severity)
            prev, i = token, i + 1

    (begin, end, _), *bodies = scopes(parsed)
    walk(begin, end, module_vars)
    for begin, end, symbol in bodies:
        walk(begin, end, {param.key for param in symbol.params} if symbol else set())


def scopes(parsed: Parsed) -> list[tuple[int, int, Symbol | None]]:
    """Token ranges (begin, end, symbol): the module head, each procedure body, the main program.

    The head runs up to the first procedure (the whole module without procedures); the
    main program, symbol None as the head's, follows the last one.
    """
    tokens = parsed.tokens
    closers = {'procedure': ('конецпроцедуры', 'endprocedure'), 'function': ('конецфункции', 'endfunction')}
    definitions = sorted((start, last, symbol) for start, (last, symbol) in parsed.declarations.items()
                         if not symbol.forward)
    first = definitions[0][0] if definitions else len(tokens)
    result, tail = [(0, first, None)], first
    for start, last, symbol in definitions:
        end = next((j for j in range(last, len(tokens)) if tokens[j].key in closers[symbol.kind]
                    and tokens[j-1].text != '.' and (j + 1 == len(tokens) or tokens[j+1].text != '=')),
                   len(tokens))
        result.append((last, end, symbol))
        tail = end + 1
    if definitions:
        result.append((tail, len(tokens), None))
    return result


def _ungroup(parsed, start, end):
    tokens = parsed.tokens
    while start < end and tokens[start].text == '(' and parsed.pairs.get(start) == end - 1:
        start, end = start + 1, end - 1
    return start, end


def _value_list_comparison(parsed, start, end):
    """Return the variable and the truth value which proves its current type."""
    start, end = _ungroup(parsed, start, end)
    tokens = parsed.tokens
    negated = start < end and tokens[start].key in ('не', 'not')
    if negated:
        start, end = _ungroup(parsed, start + 1, end)
    keys = [t.key for t in tokens[start:end]]
    if len(keys) < 6:
        return None, None
    equal = '=' in keys
    operator = ['='] if equal else ['<', '>']
    split = next((i for i, key in enumerate(keys) if key == operator[0]), len(keys))
    if keys[split:split + len(operator)] != operator:
        return None, None
    call, literal = keys[:split], keys[split + len(operator):]
    if len(call) == 1:
        call, literal = literal, call
    if literal not in (['"списокзначений"'], ['"valuelist"']):
        return None, None
    if len(call) == 7 and call[0] in CHANGE_CASE and call[1] == '(' and call[-1] == ')':
        call = call[2:-1]
    if (len(call) == 4 and call[0] in TYPE_NAME
            and call[1] == '(' and call[2].isidentifier() and call[3] == ')'):
        return call[2], equal != negated
    return None, None


def _type_test_edges(parsed, start, end, on_true, on_false):
    """Facts implied by a comparison, or by all conjuncts / all negated disjuncts."""
    tokens = parsed.tokens
    start, end = _ungroup(parsed, start, end)
    parts, operators = [], set()
    left = i = start
    while i < end:
        if tokens[i].key in CONNECTIVES and (i == start or tokens[i-1].text != '.'):
            parts.append((left, i))
            operators.add('and' if tokens[i].key in ('и', 'and') else 'or')
            left = i + 1
        i = parsed.pairs.get(i, i) + 1
    parts.append((left, end))
    safe = {True: set(), False: set()}
    # Another call in a compound test could change an argument after checking its type.
    pure = LOGICAL_OPERATORS | TYPE_NAME | CHANGE_CASE
    may_mutate = operators and any(tokens[i].kind == 'id' and tokens[i+1].text == '('
                                   and (tokens[i].key not in pure or (i > start and tokens[i-1].text == '.'))
                                   for i in range(start, end - 1))
    if len(operators) <= 1 and not may_mutate:
        for left, right in parts:
            name, proof = _value_list_comparison(parsed, left, right)
            if name and (not operators or proof == ('and' in operators)):
                safe[proof].add(name)
    return [(on_true, safe[True]), (on_false, safe[False])]


def _flow_branches(parsed, begin, end, *, refine_types=True):
    """Token successors and any receiver types proven on those edges."""
    tokens = parsed.tokens
    edges, conditionals, loops, attempts = {}, [], [], []
    def split(start, stop, yes, no):
        if refine_types:
            return _type_test_edges(parsed, start, stop, yes, no)
        left, right = _ungroup(parsed, start, stop)
        if (right == left + 3 and tokens[left+1].text == '='
                and all(t.kind == 'number' and t.text.isdecimal() and len(t.text) <= 15
                        for t in (tokens[left], tokens[left+2]))):
            same = int(tokens[left].text) == int(tokens[left+2].text)
            return [(yes if same else no, None)]
        return [(yes, None), (no, None)]

    for i in range(begin, end):
        key = tokens[i].key
        if i > begin and tokens[i-1].text == '.':
            continue
        if key in IF:
            conditionals.append([i])
        elif key in THEN | ELSIF | ELSE and conditionals:
            conditionals[-1].append(i)
        elif key in ('конецесли', 'endif') and conditionals:
            markers = conditionals.pop() + [i]
            for head, then, following in zip(markers, markers[1:], markers[2:]):
                if tokens[head].key in IF | ELSIF and tokens[then].key in THEN:
                    edges[then] = split(head + 1, then, then + 1, following + 1)
                if tokens[then].key in ELSE | ELSIF:
                    edges[then] = [(i + 1, None)]
        elif key in WHILE | {'для', 'for'}:
            loops.append((i, []))
        elif key in DO | {'прервать', 'break', 'продолжить', 'continue'} and loops:
            loops[-1][1].append(i)
        elif key in ('конеццикла', 'enddo') and loops:
            head, markers = loops.pop()
            edges[i] = [(head, None)]
            for at in markers:
                if tokens[at].key in DO:
                    edges[at] = split(head + 1, at, at + 1, i + 1)
                else:
                    target = head if tokens[at].key in ('продолжить', 'continue') else i + 1
                    edges[at] = [(target, None)]
        elif key in ('попытка', 'try'):
            attempts.append([i])
        elif key in ('исключение', 'except') and attempts:
            attempts[-1].append(i)
        elif key in ('конецпопытки', 'endtry') and attempts:
            markers = attempts.pop()
            if len(markers) == 2:
                start, handler = markers
                edges[handler] = [(i + 1, None)]
                # A handler can see the input state or the effects of any completed call.
                for at in range(start, handler):
                    if at == start or tokens[at].text == ')':
                        edges.setdefault(at, [(at + 1, None)]).append((handler + 1, None))
    return edges


def check_form_parameters(parsed: Parsed, own):
    """L7720: a nonmodal OpenForm can replace its second argument with a form context."""
    tokens = parsed.tokens
    open_forms = {'открытьформу', 'openform'} - own
    if not any(t.key in open_forms for t in tokens):
        return
    for begin, end, _ in scopes(parsed):
        opened, reads, assignments, returns = {}, {}, {}, set()
        for i in range(begin, end):
            token = tokens[i]
            if token.kind != 'id' or i in parsed.header_tokens or (i > begin and tokens[i-1].text == '.'):
                continue
            if i + 1 < end and token.key in open_forms and tokens[i+1].text == '(' and i+1 in parsed.pairs:
                close = parsed.pairs[i+1]
                args = split_arguments(tokens, i+2, close)
                if len(args) >= 2 and len(args[1]) == 1 and args[1][0].kind == 'id':
                    opened[close] = args[1][0].key
            if (i + 3 < end and tokens[i+1].text == '.' and tokens[i+2].key in ('получить', 'get')
                    and tokens[i+3].text == '('):
                reads[i] = token.key
            if not parsed.starts_statement(i, tokens[i-1] if i > begin else None):
                continue
            assigning = i + 1 < end and tokens[i+1].text == '=' and token.key not in KEYWORDS
            if not assigning and token.key not in RETURN:
                continue
            rhs = i + (2 if assigning else 1)
            stop = rhs
            while (stop < end and tokens[stop].text != ';' and tokens[stop].key not in STATEMENT_END
                   and stop not in parsed.recovered_statement_starts):
                stop = parsed.pairs.get(stop, stop) + 1
            if assigning and stop > rhs:
                left, right = _ungroup(parsed, rhs, stop)
                alias = tokens[left].key if right == left + 1 and tokens[left].kind == 'id' else None
                assignments[stop - 1] = (token.key, alias)
            elif token.key in RETURN:
                returns.add(stop - 1)

        if not opened or not reads:
            continue
        edges = _flow_branches(parsed, begin, end)
        # A join takes the union: a warning needs just one path from an open to this read.
        incoming = {begin: set()}
        pending = deque([begin])
        while pending:
            i = pending.popleft()
            state = incoming[i].copy()
            if i in opened:
                state.add(opened[i])
            if i in assignments:
                name, alias = assignments[i]
                if alias in state:
                    state.add(name)
                else:
                    state.discard(name)
            if i in returns:
                continue
            for target, safe in edges.get(i, [(i + 1, None)]):
                if target >= end:
                    continue
                passed = state - safe if safe else state
                if target not in incoming or not passed <= incoming[target]:
                    incoming.setdefault(target, set()).update(passed)
                    pending.append(target)
        for i, name in reads.items():
            if name in incoming.get(i, ()):
                parsed.report(tokens[i+2], 'L7720',
                              f'После ОткрытьФорму переменная {tokens[i].text} может содержать ГрупповойКонтекст. '
                              'Прочитайте Форма.Параметр у открытой формы, используйте сохранённый список '
                              'или проверьте текущий тип на СписокЗначений.', 'warning')


def check_metadata_names(parsed: Parsed, catalog: Catalog, own: set[str], strict=False):
    """L7712 objects through global attributes, L7713 "Type.Kind" arguments, absent from the base's metadata.

    Both are late bound in 7.7 (docs/tasks/018-metadata-names-acceptance.md): the
    module loads, and the line fails when it runs or, for type names of columns and
    empty values, quietly keeps the type without its kind. A processing may serve
    several configurations and check Метаданные.<Класс>("Имя").Выбран() first, hence
    warnings; inside an Если that checks the name they are left out (task 019).
    """
    metadata = parsed.source.metadata
    if metadata is None:
        return
    objects, tokens = metadata.objects(), parsed.tokens
    severity = 'error' if strict else 'warning'
    base = metadata.describe()

    def follows(index, text):
        return index < len(tokens) and tokens[index].text == text

    for i, token in enumerate(tokens):
        if token.kind != 'id':
            continue
        method = bool(i) and tokens[i-1].text == '.'
        if (token.key in GLOBAL_OBJECTS and not method and follows(i + 1, '.') and i + 2 < len(tokens)
                and tokens[i+2].kind == 'id' and not follows(i + 3, '(')):
            name, kind = tokens[i+2], GLOBAL_OBJECTS[token.key]
            if name.key not in objects[kind]:
                if parsed.is_guarded(i, {(kind, name.key)}):
                    continue
                parsed.report(name, 'L7712', f'{token.text}.{name.text}: в метаданных {base} нет объекта '
                              f'{kind}.{name.text}. 1С 7.7 загружает модуль, а исполнение строки прерывает '
                              f'«Поле агрегатного объекта не обнаружено ({name.text})».', severity)
            elif (kind == 'Перечисление' and follows(i + 3, '.') and i + 4 < len(tokens)
                  and tokens[i+4].kind == 'id' and not follows(i + 5, '(')):
                value = tokens[i+4]
                if value.key not in metadata.enum_values(name.text) and not parsed.is_guarded(i, {(None, value.key)}):
                    parsed.report(value, 'L7712', f'{token.text}.{name.text}.{value.text}: у перечисления '
                                  f'{objects[kind][name.key]} в метаданных {base} нет значения {value.text}. '
                                  '1С 7.7 загружает модуль, а исполнение строки прерывает «Поле агрегатного '
                                  f'объекта не обнаружено ({value.text})».', severity)
        elif (token.key in catalog.type_functions and follows(i + 1, '(') and (method or token.key not in own)
              and not (method and catalog.type_functions[token.key] in catalog.global_type_functions)):
            end = parsed.pairs.get(i + 1)
            for part in split_arguments(tokens, i + 2, end) if end is not None else ():
                match = TYPE_STRING.match(part[0].text) if len(part) == 1 and part[0].kind == 'string' else None
                classes = TYPE_PREFIXES.get(match.group(1).casefold()) if match else None
                if not classes or match.group(1).casefold() == 'журнал' and match.group(2).casefold() == 'подчиненные':
                    continue
                if not any(match.group(2).casefold() in objects[kind] for kind in classes) and not parsed.is_guarded(
                        i, {(kind, match.group(2).casefold()) for kind in classes}):
                    where = ' или '.join(f'{kind}.{match.group(2)}' for kind in classes)
                    outcome = TYPE_FUNCTIONS[catalog.type_functions[token.key]]
                    parsed.report(part[0], 'L7713', f'{token.text}({part[0].text}): в метаданных {base} нет '
                                  f'объекта {where}. {outcome}.', severity)


def metadata_guards(tokens: list[Token]) -> list[tuple[int, int, set]]:
    """Если statements whose conditions check names in Метаданные: (Если, КонецЕсли, guards).

    A guard is (class, casefolded name) of Метаданные.<Класс>("Имя"), or (None, casefolded
    name) of an attribute or value checked after it (.Реквизит("Имя"), .Значение("Имя")…)
    and of Метаданные.ОбщийРеквизитДокумента("Имя"). Every branch of the statement counts:
    the check may be "= 1" or "= 0".
    """
    def at(j, text):
        return j < len(tokens) and tokens[j].text == text

    def name(j):
        match = NAME_STRING.match(tokens[j].text) if j < len(tokens) and tokens[j].kind == 'string' else None
        return match.group(1).casefold() if match else None

    regions, stack, condition = [], [], None
    for i, token in enumerate(tokens):
        if token.kind != 'id' or (i and tokens[i-1].text == '.'):
            continue
        if token.key in ('если', 'if'):
            stack.append((i, set()))
            condition = stack[-1][1]
        elif token.key in ('иначеесли', 'elsif', 'elseif') and stack:
            condition = stack[-1][1]
        elif token.key in ('тогда', 'then'):
            condition = None
        elif token.key in ('конецесли', 'endif') and stack:
            start, guards = stack.pop()
            if guards:
                regions.append((start, i, guards))
        elif (condition is not None and token.key in ('метаданные', 'metadata') and at(i + 1, '.')
              and i + 2 < len(tokens) and at(i + 3, '(') and name(i + 4) and at(i + 5, ')')):
            member = tokens[i+2].key
            if member == GUARD_GENERAL:
                condition.add((None, name(i + 4)))
            elif member in GUARD_CLASSES:
                condition.add((GUARD_CLASSES[member], name(i + 4)))
                if (at(i + 6, '.') and i + 7 < len(tokens) and tokens[i+7].key in GUARD_MEMBERS and at(i + 8, '(')
                        and name(i + 9) and at(i + 10, ')')):
                    condition.add((None, name(i + 9)))
    return regions


def check_attributes(parsed: Parsed, catalog: Catalog, own: set[str], known: set[str], strict=False,
                     *, reaching, attribute_sites=None):
    """L7714: an attribute of an object made by СоздатьОбъект("<Тип>.<Вид>") absent from the base's metadata.

    Local variables use reaching object creations (including aliases). Module variables
    shared by procedures retain the all-assignments, single-kind fallback.
    Reference attributes lead on: Док.Сотрудник.Должность checks the catalog of Сотрудник.
    In a module of an object (task 020) its own reference attributes start the chain bare:
    Контрагент.ИНН in a document module checks the catalog of Контрагент.
    """
    metadata, owner = parsed.source.metadata, parsed.source.owner
    if metadata is None:
        return
    tokens, severity, base = parsed.tokens, 'error' if strict else 'warning', metadata.describe()
    owned = metadata.attributes(*owner) if owner and owner[0] in ATTRIBUTE_CLASSES else {}
    owned_sites = {}
    if owned and attribute_sites:
        owned_sites = {name: sites for (cls, kind, name), sites in attribute_sites.items()
                       if cls == owner[0] and kind == owner[1].casefold() and name in owned}
    module_vars, dialog = module_variables(parsed), parsed.source.dialog or frozenset()
    # Binding -> (class, kind, assignment token) of the object it holds; None: anything else.
    held, uses = {}, []

    def follows(index, text):
        return index < len(tokens) and tokens[index].text == text

    def created(i):
        """(class, kind) of "= СоздатьОбъект("<Тип>.<Вид>")" ending the statement after tokens[i], or None."""
        call = tokens[i+2] if i + 2 < len(tokens) else None
        if (call is None or call.kind != 'id' or catalog.type_functions.get(call.key) != 'СоздатьОбъект'
                or call.key in own or not follows(i + 3, '(')):
            return None
        end = parsed.pairs.get(i + 3)
        parts = split_arguments(tokens, i + 4, end) if end is not None else []
        match = TYPE_STRING.match(parts[0][0].text) if len(parts) == 1 and len(parts[0]) == 1 \
            and parts[0][0].kind == 'string' else None
        if (not match or match.group(3) or match.group(1).casefold() not in OBJECT_CLASSES
                or not (end + 1 == len(tokens) or tokens[end+1].text == ';' or tokens[end+1].key in STATEMENT_END)):
            return None
        cls = OBJECT_CLASSES[match.group(1).casefold()]
        kind = metadata.objects()[cls].get(match.group(2).casefold())
        return (cls, kind) if kind else None

    def assign(name, value):
        if name is not None:
            previous = held.get(name, value)
            held[name] = previous if previous and value and previous[:2] == value[:2] else None

    for number, (begin, end, symbol) in enumerate(scopes(parsed)):
        local = {param.key for param in symbol.params} if symbol else set()
        for key in local:
            held[('local', number, key)] = None
        starts, prev = [], None
        for i in range(begin, end):
            if i in parsed.header_tokens:
                prev = None
                continue
            if parsed.starts_statement(i, prev):
                starts.append(i)
                if symbol and tokens[i].key in ('перем', 'var'):
                    # A name follows Перем or a comma, as check_declarations reads it.
                    j, depth, expect = i + 1, 0, True
                    while j < end and tokens[j].text != ';':
                        depth += {'[': 1, ']': -1}.get(tokens[j].text, 0)
                        if tokens[j].text == ',' and not depth:
                            expect = True
                        elif tokens[j].kind == 'id' and not depth and expect:
                            local.add(tokens[j].key)
                            expect = False
                        j += 1
            prev = tokens[i]

        def bound(key):
            """The variable a name in this scope stands for; None: a global or form name."""
            if key in local:
                return ('local', number, key)
            if key in module_vars:
                return ('module', key)
            if key in owned:
                return ('owner', key)
            if key in known or key in dialog:
                return None
            return ('module', key) if not number else ('local', number, key)

        for i in starts:
            token = tokens[i]
            if token.kind == 'id' and token.key in ('для', 'for') and i + 1 < end and tokens[i+1].kind == 'id':
                assign(bound(tokens[i+1].key), None)
            elif token.kind == 'id' and token.key not in KEYWORDS and follows(i + 1, '='):
                kind = created(i)
                assign(bound(token.key), kind and (*kind, token))
        procedure = symbol.name if symbol else None
        for i in range(begin, end):
            token = tokens[i]
            if token.kind != 'id' or i in parsed.header_tokens or (i and tokens[i-1].text in ('.', '~')):
                continue
            sites = owned_sites.get(token.key)
            if sites is not None and bound(token.key)[0] == 'owner' and not follows(i + 1, '('):
                sites.add(AttributeSite(parsed.source.path, parsed.source.module, token.line,
                                        token.column, procedure, token.text))
            if token.key in own and follows(i + 1, '(') and parsed.pairs.get(i + 1) is not None:
                for part in split_arguments(tokens, i + 2, parsed.pairs[i + 1]):
                    if len(part) == 1 and part[0].kind == 'id':
                        assign(bound(part[0].key), None)
            elif follows(i + 1, '.') and not follows(i + 3, '(') and bound(token.key):
                uses.append((i, bound(token.key), procedure))
    for key in held:
        if key[0] == 'module' and module_vars.get(key[1]):
            held[key] = None
    for i, key, procedure in uses:
        if key[0] == 'owner':
            if owned[key[1]].target is None:
                continue
            (cls, kind), via = owned[key[1]].target, f' (реквизит {tokens[i].text})'
            origin = f'{tokens[i].text} — реквизит {owner[0]}.{owner[1]}, чей это модуль'
            variants = {(cls, kind): (via, origin)}
        elif i in reaching:
            variants = {}
            for cls, kind, made in reaching[i]:
                origin = f'{tokens[i].text} — СоздатьОбъект("{cls}.{kind}") в строке {tokens[made].line}'
                variants.setdefault((cls, kind), ('', origin))
        elif held.get(key):
            cls, kind, made = held[key]
            variants = {(cls, kind): ('', f'{tokens[i].text} — СоздатьОбъект("{cls}.{kind}") в строке {made.line}')}
        else:
            continue
        j, path = i, [tokens[i].text]
        while (variants and follows(j + 1, '.') and j + 2 < len(tokens) and tokens[j+2].kind == 'id'
               and not follows(j + 3, '(')):
            name = tokens[j+2]
            path.append(name.text)
            parsed.attributes_checked += 1
            missing, next_types = [], {}
            unresolved = False
            guarded = None
            for (cls, kind), (via, origin) in variants.items():
                if name.key in catalog.object_attributes[cls]:
                    unresolved = True
                    continue
                attribute = metadata.attributes(cls, kind).get(name.key)
                if attribute is None:
                    if guarded is None:
                        guarded = parsed.is_guarded(i, {(None, name.key)})
                    if guarded:
                        continue
                if attribute_sites is not None:
                    sites = attribute_sites.get((cls, kind.casefold(), name.key))
                    if sites is not None:
                        sites.add(AttributeSite(parsed.source.path, parsed.source.module, name.line,
                                                name.column, procedure, '.'.join(path)))
                if attribute is None:
                    missing.append((f'{cls}.{kind}{via}', origin))
                    continue
                if attribute.target:
                    next_types[attribute.target] = (f' (реквизит {name.text})', origin)
                else:
                    unresolved = True
            if missing:
                types = ', '.join(item[0] for item in missing)
                prefix = 'у объекта' if len(variants) == 1 else 'для возможных типов'
                parsed.report(name, 'L7714', f'{".".join(path)}: {prefix} {types} в метаданных '
                              f'{base} нет реквизита {name.text}; {missing[0][1]}. Для такого объекта '
                              'исполнение строки прерывает «Поле агрегатного объекта не обнаружено '
                              f'({name.text})».', severity)
            if unresolved:
                break
            variants = next_types
            j += 2


def module_variables(parsed: Parsed) -> dict[str, bool]:
    """Module variables declared "Перем Имя [Экспорт]" before the first procedure: name → exported."""
    tokens, names = parsed.tokens, {}
    first = min(parsed.declarations, default=len(tokens))
    i = 0
    while i < first:
        if tokens[i].key in ('перем', 'var') and (not i or tokens[i-1].text == ';'):
            depth, current, i = 0, None, i + 1
            while i < first and tokens[i].text != ';':
                token = tokens[i]
                depth += {'[': 1, ']': -1}.get(token.text, 0)
                if token.kind == 'id' and not depth:
                    if token.key in ('экспорт', 'export'):
                        if current:
                            names[current] = True
                    else:
                        current = token.key
                        names.setdefault(current, False)
                i += 1
        i += 1
    return names


def exported_variables(parsed: Parsed) -> set[str]:
    """Module variables declared "Перем Имя Экспорт" before the first procedure."""
    return {name for name, exported in module_variables(parsed).items() if exported}


def ert_dialog(compound: CompoundFile, entry=None) -> frozenset[str] | None:
    """Names the form's module reads without declaration (the ERT's form or this dialog entry's).

    The dialog's controls and list columns (Browser/Fixed, the identifier is field 7), Таблица
    if the form lists worksheets, and the named areas of the form's table, the worksheet its
    Container.Profile names (task 020). None if the dialog is unreadable or that table is not
    a worksheet this reader knows.
    """
    try:
        entry = compound.find_stream(DIALOG_STREAM) if entry is None else entry
        text = decode_dialog(compound.read_stream(entry))
        names = {control.identifier for control in dialog_controls(text)}
        for section in parse_dialog(text)[1:]:
            if isinstance(section, list) and section[:1] == ['Browser']:
                for item in section[1:]:
                    if isinstance(item, list) and item[:1] == ['Fixed']:
                        names.update(record[7] for record in item[1:]
                                     if isinstance(record, list) and len(record) > 7 and isinstance(record[7], str))
    except ErtError:
        return None
    paths = cfb_paths(compound)
    folder = paths.get(entry.entry_id, '').rpartition('/')[0]
    streams = {path: item for item_id, path in paths.items()
               for item in [compound.directory_entries[item_id]] if item.object_type == 2}

    def sibling(name):
        found = streams.get(f'{folder}/{name}' if folder else name)
        return None if found is None else compound.read_stream(found)

    contents = sibling('Container.Contents') or b''
    if worksheets(contents):
        names.update(FORM_TABLE)
    worksheet = form_table(contents, sibling('Container.Profile') or b'')
    if worksheet is not None:
        table = sibling(worksheet)
        areas = area_names(table) if table is not None else None
        if areas is None:
            return None
        names.update(areas)
    # Only identifiers are names a module reads; an area "200" or a column without one adds nothing.
    return frozenset(name.casefold() for name in names if name)


def dialog_context(path: Path) -> frozenset[str]:
    """Form context for text modules: an explicit ERT's dialog or form description, or an error."""
    if path.suffix.casefold() == '.json':
        from .form77 import dialog_identifiers, loads
        try:
            return dialog_identifiers(loads(path.read_bytes()))
        except ErtError as error:
            raise ValueError(f'{path.name}: {error}') from None
    if path.suffix.casefold() != '.ert':
        raise ValueError(f'Контекст формы задаётся файлом ERT или описанием формы JSON: {path}')
    dialog = ert_dialog(CompoundFile(path.read_bytes()))
    if dialog is None:
        raise ValueError(f'В {path.name} нет читаемого диалога формы.')
    return dialog


def cfb_paths(compound: CompoundFile) -> dict[int, str]:
    entries, paths, seen = compound.directory_entries, {}, set()
    pending = [(struct.unpack_from('<I', entries[0].raw, 76)[0], '')]
    while pending:
        index, parent = pending.pop()
        if index == 0xffffffff:
            continue
        if index >= len(entries) or index in seen:
            raise ErtError('Повреждено дерево каталогов OLE.')
        seen.add(index)
        entry = entries[index]
        left, right, child = struct.unpack_from('<III', entry.raw, 68)
        path = parent + '/' + entry.name if parent else entry.name
        paths[index] = path
        pending.extend([(left, parent), (right, parent)])
        if entry.object_type in (1, 5):
            pending.append((child, path))
    return paths


def load_sources(path: Path, own_metadata_names=True) -> list[Source]:
    """Modules of a text, ERT or 1Cv7.MD; a 1Cv7.MD's own object names unless only its exports are wanted."""
    path = path.resolve()
    if path.suffix.casefold() not in ('.ert', '.md'):
        # Existing decoder prints encoding notes; keep JSON stdout machine-readable.
        with contextlib.redirect_stdout(sys.stderr):
            text = decode_source_bytes(path.read_bytes(), path)
        return [Source(str(path), '', text)]
    data = path.read_bytes()
    compound = CompoundFile(data)
    is_md = path.suffix.casefold() == '.md'
    # Modules of a configuration run on its own metadata (L7712-L7714).
    metadata = own_metadata(compound, data, path) if own_metadata_names and is_md else None
    result = _container_sources(path, compound, metadata, is_md)
    if not result:
        raise ErtError(f'В {path.name} не найдены модули кода.')
    return result


def load_configuration_sources(path: Path):
    """Return the schema and code modules read from the same MD snapshot."""
    path = path.resolve()
    if path.suffix.casefold() != '.md':
        raise ValueError(f'Метаданные базы задаются файлом 1Cv7.MD: {path}')
    data = path.read_bytes()
    compound = CompoundFile(data)
    metadata = own_metadata(compound, data, path)
    if metadata is None:
        raise ErtError(f'В {path.name} не найдены метаданные конфигурации.')
    return metadata, _container_sources(path, compound, metadata, is_md=True)


def _container_sources(path, compound, metadata, is_md):
    paths = cfb_paths(compound)
    dialog = None if is_md else ert_dialog(compound)
    streams = {paths[entry.entry_id]: entry for entry in compound.directory_entries
               if entry.object_type == 2 and entry.entry_id in paths}
    result = []
    for entry in compound.directory_entries:
        if entry.object_type != 2 or entry.name != 'MD Programm text':
            continue
        module = paths.get(entry.entry_id, '')
        # TypedText also contains user help: those streams are prose, not code.
        if module.startswith('TypedText/') and not re.match(r'TypedText/(ModuleText|Transact)_Number\d+/', module):
            continue
        raw = compound.read_stream(entry)
        try:
            text = zlib.decompress(raw, -15).decode('cp1251')
        except (zlib.error, UnicodeError) as exc:
            raise ErtError(f'Не удалось прочитать модуль {module}: {exc}') from exc
        owner = None
        if is_md:
            dialog, owner = md_context(compound, streams, module, metadata)
        result.append(Source(str(path), module, text, module.startswith('TypedText/ModuleText_Number1/'), dialog,
                             metadata, owner))
    return result


def md_context(compound: CompoundFile, streams: dict, module: str, metadata):
    """(dialog, owner) of a 1Cv7.MD module (task 020): a form's dialog is its folder's Dialog Stream,
    a document module (Transact) and the global module have an empty one; the owner is the
    object it belongs to."""
    match = re.match(r'(?:\w+/)?(\w+?)_Number(\d+)/', module)
    if not match:
        return None, None
    folder, number = match.group(1), int(match.group(2))
    if folder in UNMODELLED_FORMS:
        return None, None
    owner = metadata.owner(folder, number) if metadata is not None else None
    sibling = streams.get(module.rsplit('/', 1)[0] + '/' + DIALOG_STREAM)
    if sibling is not None:
        return ert_dialog(compound, sibling), owner
    return (frozenset() if folder in ('Transact', 'ModuleText') else None), owner


def own_metadata(compound: CompoundFile, data: bytes, path: Path):
    """The names of a 1Cv7.MD for its own modules; None if it has no metadata stream."""
    from .metadata77 import STREAM, Metadata
    if not any(entry.object_type == 2 and entry.name == STREAM for entry in compound.directory_entries):
        return None
    return base_metadata(Metadata(data, path))


def base_metadata(metadata):
    """Metadata whose object and attribute names have been read: an unknown record refuses the analysis up front."""
    metadata.objects()
    metadata.attributes('Справочник', '')
    return metadata


def load_metadata(path: Path):
    """--metadata: the 1Cv7.MD of the base the modules run on."""
    from .metadata77 import load
    if path.suffix.casefold() != '.md':
        raise ValueError(f'Метаданные базы задаются файлом 1Cv7.MD: {path}')
    return base_metadata(load(path))


def global_module(path: Path, *, data: bytes | None = None) -> Source | None:
    """The global module of a 1Cv7.MD alone, as the global context of other modules (task 022), or None."""
    path = path.resolve()
    compound = CompoundFile(path.read_bytes() if data is None else data)
    paths = cfb_paths(compound)
    for entry in compound.directory_entries:
        module = paths.get(entry.entry_id, '')
        if entry.object_type == 2 and entry.name == 'MD Programm text' and module.startswith('TypedText/ModuleText_Number1/'):
            try:
                text = zlib.decompress(compound.read_stream(entry), -15).decode('cp1251')
            except (zlib.error, UnicodeError) as exc:
                raise ErtError(f'Не удалось прочитать глобальный модуль {path.name}: {exc}') from exc
            return Source(str(path), module, text, True, frozenset())
    return None


def load_global_sources(path: Path) -> list[Source]:
    suffix = path.suffix.casefold()
    if suffix == '.md':
        source = global_module(path)
        if source is None:
            raise ValueError(f'Глобальный модуль не найден: {path}')
        return [source]
    if suffix == '.ert':
        raise ValueError('--globals принимает текст глобального модуля или MD, не ERT.')
    return load_sources(path, own_metadata_names=False)


SOURCE_SUFFIXES = ('.1s', '.bsl', '.ert')


def collect_paths(inputs: list[str], include=(), *, extensions=SOURCE_SUFFIXES) -> list[Path]:
    """Collect explicit files and recursively add default extensions and matching basenames."""
    paths = set()
    masks = [pattern.casefold() for pattern in include]
    for name in inputs:
        path = Path(name)
        if not path.exists():
            raise ValueError(f'Входной путь не существует: {path}')
        if path.is_dir():
            for item in path.rglob('*'):
                matches = item.suffix.casefold() in extensions or any(
                    fnmatchcase(item.name.casefold(), mask) for mask in masks)
                if (matches and item.is_file()
                        and not any(p in ('.git', '.venv', '__pycache__') for p in item.relative_to(path).parts)):
                    paths.add(item.resolve())
        else:
            paths.add(path.resolve())
    if not paths:
        if masks:
            raise ValueError('Не найдено исходных файлов со стандартными расширениями или по указанным маскам.')
        if extensions != SOURCE_SUFFIXES:
            raise ValueError(f"Не найдено исходных файлов ({', '.join(extensions)}).")
        raise ValueError('Не найдено исходных файлов (.1s, .bsl, .ert); TXT и MD укажите явно.')
    return sorted(paths, key=str)


def load_builtins() -> set[str]:
    data = json.loads(files('harness77').joinpath('lint77-builtins.json').read_text(encoding='utf-8'))
    return {name.casefold() for name in data['functions']}


def owner_names(source: Source, catalog: Catalog) -> set[str]:
    """Names a module of an object reads without declaration (task 020): its attributes and its class's."""
    if source.owner is None or source.metadata is None:
        return set()
    cls, kind = source.owner
    own = source.metadata.attributes(cls, kind) if cls in ATTRIBUTE_CLASSES else None
    return set(own or ()) | catalog.object_attributes[cls]


def skipped_declaration_check(source: Source) -> dict:
    suffix = Path(source.path).suffix.casefold()
    if suffix == '.md':
        reason = 'Линтер не смог определить контекст этого модуля конфигурации. Проверьте модуль в Конфигураторе.'
    elif suffix == '.ert':
        reason = 'Не удалось прочитать контекст формы ERT. Проверьте диалог и таблицу формы.'
    else:
        reason = ('Нет контекста формы. Для текстового модуля укажите --dialog с его ERT или описанием формы JSON. '
                  'Для модуля конфигурации проверьте собранный 1Cv7.MD.')
    return {'rule': 'L7711', 'path': source.path, 'module': source.module,
            'message': 'Пропущена проверка неопределённых переменных. ' + reason}


def lint_status(errors, skipped_checks):
    if errors:
        return FAILED
    return BLOCKED if skipped_checks else PASSED


def _checked_module(source: Source, role: str, global_module: str | None) -> dict:
    rules = []
    if role == 'input':
        if source.dialog is not None:
            rules.append('L7711')
        if source.metadata is not None:
            rules.extend(('L7712', 'L7713', 'L7714'))
    return {'path': source.path, 'module': source.module, 'role': role,
            'dialog': source.dialog is not None, 'global_module': global_module,
            'metadata': source.metadata is not None, 'context_rules': rules}


def analyze(sources: list[Source], global_sources=(), allow=(), strict=False, *,
            attribute_sites: dict[tuple[str, str, str], set[AttributeSite]] | None = None) -> dict:
    """Optionally collect attribute sites for selected (class, folded object, folded member) keys."""
    from .lint_flow77 import reaching_objects

    parsed = [parse(source) for source in sources]
    external = [parse(source) for source in global_sources]
    # A local form's exported function is NOT a global function of the infobase.
    external_symbols = {}
    own_globals = {}
    symbol_sources = [(item, external_symbols) for item in external]
    symbol_sources.extend((item, own_globals.setdefault(item.source.path, {}))
                          for item in parsed if item.source.is_global)
    for item, globals_ in symbol_sources:
        for key, symbol in item.symbols.items():
            if symbol.exported and not symbol.forward:
                if key in globals_ and globals_[key] != symbol:
                    raise ValueError(f'Неоднозначный глобальный контекст: {symbol.name}')
                globals_[key] = symbol
    catalog = load_catalog()
    builtins = load_builtins() | catalog.calls | {name.casefold() for name in allow}
    global_vars = set().union(*(exported_variables(item) for item in external))
    own_global_vars = {item.source.path: exported_variables(item) for item in parsed if item.source.is_global}
    known = catalog.readable | global_vars | set(external_symbols) | {name.casefold() for name in allow}
    # The global module of a configuration (task 022): of a 1Cv7.MD given as the global context, or the
    # module's own 1Cv7.MD. With it and the module's dialog or object the context of L7711 is complete.
    external_context = ('configuration' if any(item.source.is_global for item in external)
                        else 'text' if external else None)
    diagnostics = []
    checked = {}
    # Context that failed to parse must not silently produce a clean result.
    input_keys = {(item.source.path, item.source.module) for item in parsed}
    context_only = [item for item in external if (item.source.path, item.source.module) not in input_keys]
    for item in context_only:
        diagnostics.extend(item.diagnostics)
        src = item.source
        context = 'configuration' if src.is_global else 'text'
        checked[src.path, src.module] = _checked_module(src, 'global_context', context)
    for item in parsed:
        src = item.source
        global_context = 'configuration' if src.path in own_global_vars else external_context
        checked[src.path, src.module] = _checked_module(src, 'input', global_context)
        visible_globals = {**external_symbols, **own_globals.get(item.source.path, {})}
        visible_names = known.union(visible_globals, own_global_vars.get(src.path, ()))
        own = visible_globals.keys() | item.symbols.keys()
        check_calls(item, visible_globals, builtins, strict)
        check_method_arity(item, catalog, strict)
        check_form_parameters(item, own)
        check_line_length(item)
        complete = src.dialog is not None and global_context == 'configuration'
        check_declarations(item, catalog, visible_names | owner_names(src, catalog), strict, complete)
        check_metadata_names(item, catalog, own, strict)
        reaching = reaching_objects(item, catalog, own, visible_names | owner_names(src, catalog))
        check_attributes(item, catalog, own, visible_names, strict, reaching=reaching, attribute_sites=attribute_sites)
        diagnostics.extend(item.diagnostics)
    diagnostics.sort(key=lambda d: (d.path, d.module, d.line, d.column, d.rule))
    skipped_checks = [skipped_declaration_check(item.source) for item in parsed if item.source.dialog is None]
    errors = sum(d.severity == 'error' for d in diagnostics)
    contexts = {}
    for item in parsed:
        if item.source.metadata is not None:
            public = item.source.metadata.public()
            contexts.setdefault((public['path'], public['sha256']), public)
    return {'schema_version': 1, 'tool': 'lint77', 'version': VERSION,
            'status': lint_status(errors, skipped_checks), 'skipped_checks': skipped_checks,
            'modules': len(parsed), 'global_context_modules': len(context_only),
            'checked_modules': [checked[key] for key in sorted(checked)],
            'form_context_modules': len(parsed) - len(skipped_checks),
            'md_context_modules': sum(item.source.dialog is not None and Path(item.source.path).suffix.casefold() == '.md'
                                      for item in parsed),
            'metadata_context_modules': sum(item.source.metadata is not None for item in parsed),
            'metadata': list(contexts.values()),
            'metadata_guarded': sum(item.guarded for item in parsed),
            'attributes_checked': sum(item.attributes_checked for item in parsed),
            'catalog': catalog.provenance,
            'errors': errors,
            'warnings': sum(d.severity == 'warning' for d in diagnostics),
            'limitations': LIMITATIONS, 'diagnostics': [asdict(d) for d in diagnostics]}


def add_context_arguments(parser):
    parser.add_argument('--globals', action='append', default=[], metavar='FILE',
                        help='Текст глобального модуля или MD с экспортными процедурами, функциями и переменными. '
                             'Можно повторять.')
    parser.add_argument('--allow', action='append', default=[], metavar='NAME',
                        help='Явно разрешить функцию внешнего контекста; можно повторять.')
    parser.add_argument('--dialog', type=Path, metavar='FORM.ert',
                        help='ERT или описание формы JSON: контекст формы текстовых модулей (для L7711).')
    parser.add_argument('--metadata', type=Path, metavar='1Cv7.MD',
                        help='Метаданные базы, на которой исполняются модули TXT/1S/BSL/ERT (для L7712–L7714); '
                             'модули самого 1Cv7.MD сверяются с его метаданными.')
    parser.add_argument('--strict', action='store_true', help='Неизвестные вызовы считать ошибками')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paths', nargs='+', help='Файлы TXT/1S/BSL/ERT/1Cv7.MD или каталоги исходников')
    parser.add_argument('--include', action='append', default=[], metavar='MASK',
                        help='При обходе каталогов добавлять файлы по маске имени, например "*.txt". Можно повторять.')
    add_context_arguments(parser)
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--output', type=Path, help='Записать отчёт в файл')
    parser.add_argument('--version', action='version', version=VERSION)
    args = parser.parse_args(argv)
    try:
        inputs = collect_paths(args.paths, args.include)
        contexts = [Path(name).resolve() for name in args.globals]
        if args.output:
            protected = inputs + contexts + ([args.dialog.resolve()] if args.dialog else []) + (
                [args.metadata.resolve()] if args.metadata else []) + [
                Path(__file__).resolve()] + [Path(__file__).with_name(name).resolve() for name in (
                    'lint77-builtins.json', 'lint77-globals.json', 'lint77-signatures.json', 'catalog77.json')]
            if (args.output.resolve() in set(protected)
                    or (args.output.exists() and any(os.path.samefile(args.output, path) for path in protected))):
                raise ValueError('Путь отчёта совпадает с исходником, контекстом или файлом инструмента.')
        sources = [source for path in inputs for source in load_sources(path)]
        if args.dialog:
            dialog = dialog_context(args.dialog)
            for source in sources:
                if Path(source.path).suffix.casefold() not in ('.ert', '.md'):
                    source.dialog = dialog
        if args.metadata:
            metadata = load_metadata(args.metadata)
            for source in sources:
                if Path(source.path).suffix.casefold() != '.md':
                    source.metadata = metadata
        global_sources = [s for path in dict.fromkeys(contexts) for s in load_global_sources(path)]
        report = analyze(sources, global_sources, args.allow, args.strict)
        if args.format == 'json':
            output = json.dumps(report, ensure_ascii=False, indent=2) + '\n'
        else:
            rows = []
            global_labels = {None: 'нет', 'text': 'текст', 'configuration': 'из MD'}
            for checked in report['checked_modules']:
                module = f"::{checked['module']}" if checked['module'] else ''
                role = 'исходник' if checked['role'] == 'input' else 'глобальный контекст'
                rules = ', '.join(checked['context_rules']) or 'нет'
                rows.append(f"{checked['path']}{module} [{role}]  диалог={'да' if checked['dialog'] else 'нет'}, "
                            f"глобальный модуль={global_labels[checked['global_module']]}, "
                            f"метаданные={'да' if checked['metadata'] else 'нет'}, проверки контекста={rules}")
            for d in report['diagnostics']:
                module = f"::{d['module']}" if d['module'] else ''
                rows.append(f"{d['path']}{module}:{d['line']}:{d['column']}: "
                            f"{d['severity']} {d['rule']}: {d['message']}")
            for check in report['skipped_checks']:
                module = f"::{check['module']}" if check['module'] else ''
                rows.append(f"{check['path']}{module}: {check['rule']}. {check['message']}")
            rows.append(f"lint77 {VERSION}: модулей {report['modules']}; ошибок {report['errors']}; "
                        f"предупреждений {report['warnings']}; модулей с пропуском L7711 "
                        f"{len(report['skipped_checks'])}. Частичная проверка, не компилятор 1С.")
            output = '\n'.join(rows) + '\n'
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(output, encoding='utf-8', newline='\n')
        else:
            sys.stdout.write(output)
        return exit_code(report['status'])
    except (OSError, ValueError, ErtError, struct.error, RecursionError) as exc:
        error = {'schema_version': 1, 'tool': 'lint77', 'fatal_error': str(exc)}
        print(json.dumps(error, ensure_ascii=False) if args.format == 'json'
              else f'lint77: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stderr.reconfigure(encoding='utf-8')
    raise SystemExit(main())
