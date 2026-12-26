"""Task 138. Only these tests read the example and its independent expectations."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from harness77 import warehouse77


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / 'docs/tasks/123-data-example.json'
PUBLIC = ('case_id', 'purpose', 'scope', 'fixture')


class WarehouseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        example = json.loads(EXAMPLE.read_text(encoding='utf-8'))
        cls.expected = {key: example[key] for key in PUBLIC}
        cls.reference = example['reference_for_evaluator']
        cls.version = example['recipe_version']

    def setUp(self):
        self.case = warehouse77.generate()
        self.fixture = self.case['fixture']

    def test_recipe_matches_only_the_four_input_sections(self):
        self.assertEqual((warehouse77.SEED, warehouse77.RECIPE_VERSION), (1, 1))
        self.assertEqual(warehouse77.RECIPE_VERSION, self.version)
        self.assertEqual(set(self.case), set(PUBLIC))
        self.assertEqual(set(self.fixture), {'items', 'units', 'warehouses', 'opening', 'documents'})
        self.assertEqual(self.case, self.expected)

    def test_generation_is_file_free_and_builds_fresh_inputs(self):
        self.fixture['documents'][-1]['to'] = 'A'
        self.fixture['units'][1]['factor'] = 1
        self.case['scope']['period'].clear()
        with (
            patch('builtins.open', side_effect=AssertionError('file read')),
            patch('io.open', side_effect=AssertionError('file read')),
        ):
            self.assertEqual(warehouse77.generate(), self.expected)

    def test_independent_module_runs_emit_identical_canonical_utf8(self):
        outputs = []
        for seed in ('42', '73'):
            result = subprocess.run(
                [sys.executable, '-B', '-m', 'harness77.warehouse77'], cwd=ROOT,
                env=dict(os.environ, PYTHONPATH='src', PYTHONHASHSEED=seed),
                capture_output=True, check=True, timeout=30,
            )
            self.assertEqual(result.stderr, b'')
            outputs.append(result.stdout)
        self.assertEqual(outputs[0], outputs[1])
        text = outputs[0].decode('utf-8')
        self.assertEqual(json.loads(text), self.expected)
        canonical = json.dumps(self.expected, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        self.assertEqual(text, canonical + '\n')
        for key in ('policy', 'reference_for_evaluator', 'negative_controls', 'after_document',
                    'by_warehouse', 'all_warehouse_movements', 'external_only'):
            self.assertNotIn(f'"{key}":', text)

    def test_balances_after_each_document_and_all_turnovers(self):
        result = warehouse77.calculate(self.fixture)
        self.assertEqual(list(result['after_document']), ['D1', 'D2', 'D3', 'D4'])
        for key in ('after_document', 'by_warehouse', 'all_warehouse_movements', 'external_only'):
            with self.subTest(section=key):
                self.assertEqual(result[key], self.reference[key])
        self.assertEqual(self.case, self.expected)

    def test_recalculation_uses_opening_and_document_units_for_both_transfer_legs(self):
        self.fixture['opening'][0]['quantity'] += 1
        self.fixture['documents'][1].update(quantity=3, unit='u2')
        result = warehouse77.calculate(self.fixture)
        self.assertEqual(result['after_document']['D2'], {'A': 11, 'B': 8})
        self.assertEqual(result['by_warehouse']['A']['out'], 6)
        self.assertEqual(result['external_only'], {'opening': 13, 'in': 7, 'out': 2, 'closing': 18})

    def test_invalid_catalog_and_warehouse_links_are_rejected(self):
        for section, index, key, value in (
            ('items', 0, 'base_unit', 'missing'), ('units', 1, 'id', 'u1'),
            ('units', 1, 'factor', 0), ('warehouses', 1, 'id', 'A'),
            ('opening', 0, 'item', 'T2'), ('opening', 1, 'warehouse', 'C'),
            ('documents', 0, 'unit', 'u3'), ('documents', 1, 'from', 'C'),
            ('documents', 1, 'to', 'A'), ('documents', 2, 'id', 'D1'),
            ('documents', 3, 'to', 'C'), ('documents', 3, 'item', 'T2'),
        ):
            with self.subTest(section=section, index=index, key=key, value=value):
                fixture = deepcopy(self.fixture)
                fixture[section][index][key] = value
                with self.assertRaises(ValueError):
                    warehouse77.calculate(fixture)

    def test_return_requires_an_earlier_sale_with_enough_pieces(self):
        for basis in ('missing', 'D1', 'D2', 'D4'):
            with self.subTest(basis=basis):
                fixture = deepcopy(self.fixture)
                fixture['documents'][-1]['basis'] = basis
                with self.assertRaisesRegex(ValueError, 'basis'):
                    warehouse77.calculate(fixture)
        docs = self.fixture['documents']
        docs[-1].update(quantity=2, unit='u2')
        with self.assertRaisesRegex(ValueError, 'return quantity'):
            warehouse77.calculate(self.fixture)
        docs[-1].update(quantity=1, unit='u1', date=docs[-2]['date'])
        docs[-2], docs[-1] = docs[-1], docs[-2]
        with self.assertRaisesRegex(ValueError, 'basis'):
            warehouse77.calculate(self.fixture)

    def test_missing_sale_or_basis_is_rejected(self):
        fixture = deepcopy(self.fixture)
        del fixture['documents'][2]
        with self.assertRaisesRegex(ValueError, 'basis'):
            warehouse77.calculate(fixture)
        del self.fixture['documents'][-1]['basis']
        with self.assertRaises(ValueError):
            warehouse77.calculate(self.fixture)

    def test_returns_follow_the_sale_id_and_cannot_exceed_it_in_total(self):
        docs = self.fixture['documents']
        docs[2]['id'] = docs[3]['basis'] = 'sale-01'
        docs.append(dict(docs[3], id='D5'))
        result = warehouse77.calculate(self.fixture)
        self.assertEqual(result['after_document']['D5'], {'A': 12, 'B': 6})
        docs.append(dict(docs[3], id='D6'))
        with self.assertRaisesRegex(ValueError, 'return quantity'):
            warehouse77.calculate(self.fixture)

    def test_document_order_and_half_open_period(self):
        for index, day in ((0, '2024-12-31'), (1, '2025-01-04'), (3, '2025-02-01')):
            with self.subTest(day=day):
                fixture = deepcopy(self.fixture)
                fixture['documents'][index]['date'] = day
                with self.assertRaisesRegex(ValueError, 'date'):
                    warehouse77.calculate(fixture)
        self.fixture['documents'][0]['date'] = '2025-01-01'
        self.assertEqual(warehouse77.calculate(self.fixture)['after_document'],
                         self.reference['after_document'])

    def check_control(self, fixture, name):
        result = warehouse77.calculate(fixture)
        closing = {key: row['closing'] for key, row in result['by_warehouse'].items()}
        total = result['all_warehouse_movements']['closing']
        self.assertEqual(sum(closing.values()), total)
        self.assertEqual({**closing, 'total': total}, self.reference['negative_controls'][name])
        self.assertNotEqual(closing, self.reference['after_document']['D4'])
        self.assertEqual(result['after_document']['D4'], closing)
        self.assertEqual(self.case, self.expected)
        return result

    def test_lost_package_factor_changes_total(self):
        fixture = deepcopy(self.fixture)
        fixture['units'][1]['factor'] = 1
        result = self.check_control(fixture, 'missing_unit_factor')
        self.assertEqual(result['after_document']['D1'], {'A': 13, 'B': 2})
        self.assertEqual(result['all_warehouse_movements']['closing'], 14)

    def test_missing_transfer_preserves_external_turnover_but_changes_distribution(self):
        fixture = deepcopy(self.fixture)
        del fixture['documents'][1]
        result = self.check_control(fixture, 'missing_transfer')
        self.assertNotIn('D2', result['after_document'])
        self.assertEqual(result['external_only'], self.reference['external_only'])
        self.assertEqual(result['all_warehouse_movements'], self.reference['external_only'])
        actual = result['all_warehouse_movements']
        expected = self.reference['all_warehouse_movements']
        self.assertEqual(actual['closing'], expected['closing'])
        self.assertNotEqual((actual['in'], actual['out']), (expected['in'], expected['out']))

    def test_wrong_return_warehouse_preserves_both_totals_but_changes_distribution(self):
        fixture = deepcopy(self.fixture)
        fixture['documents'][-1]['to'] = 'A'
        result = self.check_control(fixture, 'return_to_A')
        self.assertEqual(result['after_document']['D3'], self.reference['after_document']['D3'])
        self.assertEqual(result['external_only'], self.reference['external_only'])
        self.assertEqual(result['all_warehouse_movements'], self.reference['all_warehouse_movements'])


if __name__ == '__main__':
    unittest.main()
