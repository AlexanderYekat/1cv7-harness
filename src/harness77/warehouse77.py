"""Synthetic two-warehouse recipe and local quantity calculation for one item."""

from datetime import date
import json
import sys


RECIPE_VERSION = 1
SEED = 1  # First serial number for the item and documents.
START = date(2025, 1, 1)
END = date(2025, 2, 1)


def generate():
    """Build fresh inputs without reading files or including calculation results."""
    item = f'T{SEED}'
    documents = []

    def add(day, kind, quantity, unit, links):
        doc_id = f'D{SEED + len(documents)}'
        documents.append({
            'id': doc_id, 'date': START.replace(day=day).isoformat(), 'kind': kind,
            'item': item, 'quantity': quantity, 'unit': unit, **links,
        })
        return doc_id

    add(5, 'Поступление', 3, 'u2', {'to': 'A'})
    add(9, 'Перемещение', 4, 'u1', {'from': 'A', 'to': 'B'})
    sale = add(12, 'Продажа', 2, 'u1', {'from': 'B'})
    add(15, 'Возврат', 1, 'u1', {'to': 'B', 'basis': sale})

    fixture = {
        'items': [{'id': item, 'label': f'Товар {SEED:02d}', 'base_unit': 'u1'}],
        'units': [{'id': 'u1', 'label': 'шт', 'factor': 1},
                  {'id': 'u2', 'label': 'уп', 'factor': 2}],
        'warehouses': [{'id': 'A', 'label': 'Склад А'}, {'id': 'B', 'label': 'Склад Б'}],
        'opening': [{'item': item, 'warehouse': 'A', 'quantity': 10},
                    {'item': item, 'warehouse': 'B', 'quantity': 2}],
        'documents': documents,
    }
    calculate(fixture)  # Check the links before emitting any inputs.
    return {
        'case_id': 'warehouse-return-01',
        'purpose': 'Проверка остатков после перемещения, продажи и возврата',
        'scope': {
            'catalogs': ['Товары', 'Единицы', 'Склады'],
            'documents': [doc['kind'] for doc in documents],
            'period': {'from_inclusive': START.isoformat(), 'to_exclusive': END.isoformat()},
            'required_links': ['товар', 'единица', 'склад', 'основание_возврата'],
            'dimensions': ['товар', 'склад'],
            'resources': ['количество'],
            'opening': 'explicit',
            'movements': 'derive_from_documents',
            'turnover': ['by_warehouse', 'external_only'],
            'balances': ['opening', 'after_each_document', 'closing'],
            'valuation': 'excluded',
            'batch_accounting': 'excluded',
        },
        'fixture': fixture,
    }


def _index(rows, name):
    result = {}
    for row in rows:
        key = row.get('id')
        if not isinstance(key, str) or not key or key in result:
            raise ValueError(f'{name}: invalid or duplicate id {key!r}')
        result[key] = row
    return result


def _positive(value, field):
    if type(value) is not int or value <= 0:
        raise ValueError(f'{field}: expected a positive integer')
    return value


def _opening(fixture, item_id):
    warehouses = _index(fixture['warehouses'], 'warehouses')
    by_warehouse = {}
    for row in fixture['opening']:
        warehouse = row.get('warehouse')
        if row.get('item') != item_id or warehouse not in warehouses or warehouse in by_warehouse:
            raise ValueError('Invalid item or warehouse in opening')
        quantity = row.get('quantity')
        if type(quantity) is not int or quantity < 0:
            raise ValueError('Invalid opening quantity')
        by_warehouse[warehouse] = {'opening': quantity, 'in': 0, 'out': 0, 'closing': quantity}
    if by_warehouse.keys() != warehouses.keys():
        raise ValueError('Missing opening balance')
    return by_warehouse


def _documents_in_pieces(fixture, item):
    units = _index(fixture['units'], 'units')
    factors = {key: _positive(unit.get('factor'), 'factor') for key, unit in units.items()}
    if factors.get(item.get('base_unit')) != 1:
        raise ValueError('Expected a base_unit in pieces')
    links = {
        'Поступление': {'to'}, 'Перемещение': {'from', 'to'},
        'Продажа': {'from'}, 'Возврат': {'to', 'basis'},
    }
    fields = {'id', 'date', 'kind', 'item', 'unit', 'quantity'}
    remaining_sales = {}
    previous = START
    for doc_id, doc in _index(fixture['documents'], 'documents').items():
        kind = doc.get('kind')
        if kind not in links or doc.keys() != fields | links[kind]:
            raise ValueError(f'{doc_id}: invalid kind or document links')
        day = date.fromisoformat(doc['date'])
        if not previous <= day < END:
            raise ValueError(f'{doc_id}: date outside period or out of order')
        previous = day
        if doc['item'] != item['id'] or doc['unit'] not in factors:
            raise ValueError(f'{doc_id}: unknown item or unit')
        pieces = _positive(doc['quantity'], 'quantity') * factors[doc['unit']]
        if kind == 'Продажа':
            remaining_sales[doc_id] = pieces
        elif kind == 'Возврат':
            basis = doc['basis']
            if basis not in remaining_sales or pieces > remaining_sales[basis]:
                raise ValueError(f'{doc_id}: invalid sale basis or return quantity')
            remaining_sales[basis] -= pieces
        elif kind == 'Перемещение' and doc['from'] == doc['to']:
            raise ValueError(f'{doc_id}: transfer requires different warehouses')
        yield doc, pieces


def calculate(fixture):
    """Check links and apply the documents in order, in pieces, without changing inputs."""
    items = _index(fixture['items'], 'items')
    if len(items) != 1:
        raise ValueError('Expected one item')
    item, = items.values()
    by_warehouse = _opening(fixture, item['id'])
    after = {}
    external = {'in': 0, 'out': 0}
    for doc, pieces in _documents_in_pieces(fixture, item):
        for side, flow, sign in (('from', 'out', -1), ('to', 'in', 1)):
            if side not in doc:
                continue
            if doc[side] not in by_warehouse:
                raise ValueError(f"{doc['id']}: unknown warehouse in {side}")
            row = by_warehouse[doc[side]]
            row[flow] += pieces
            row['closing'] += sign * pieces
            if doc['kind'] != 'Перемещение':
                external[flow] += pieces
        after[doc['id']] = {key: row['closing'] for key, row in by_warehouse.items()}

    totals = {field: sum(row[field] for row in by_warehouse.values())
              for field in ('opening', 'in', 'out', 'closing')}
    external['opening'] = totals['opening']
    external['closing'] = external['opening'] + external['in'] - external['out']
    return {'after_document': after, 'by_warehouse': by_warehouse,
            'all_warehouse_movements': totals, 'external_only': external}


def main():
    text = json.dumps(generate(), ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    sys.stdout.buffer.write((text + '\n').encode('utf-8'))


if __name__ == '__main__':
    main()
