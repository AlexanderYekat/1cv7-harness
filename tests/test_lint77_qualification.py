"""Every public lint rule, including warnings, through both CLI entry points."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from harness77 import cli
from stage4_fixtures import base_scenario, write_project, write_sim_stand
from test_lint77_attributes import ATTRIBUTE_TEXT
from test_metadata77 import make_md


def command(*args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = cli.main(list(map(str, args)))
    return code, json.loads(output.getvalue())


class QualificationTests(unittest.TestCase):
    def test_all_rules_from_lint_and_run_static_with_identical_inputs(self):
        cases = json.loads((Path(__file__).parent/'fixtures/lint77/rule-pairs.json').read_text(encoding='utf8'))
        self.assertEqual([p['rule'] for p in cases], [f'L77{i:02d}' for i in range(1, 26)])
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            stand = write_sim_stand(root, base_scenario())
            md = root/'1Cv7.MD'
            md.write_bytes(make_md(ATTRIBUTE_TEXT.replace('Контрагенты', 'Банки').replace('ИНН', 'КоррСчет')))
            project = write_project(root)
            project.write_text(project.read_text(encoding='utf8').replace('[build]', '[build]\nmetadata="1Cv7.MD"'),
                               encoding='utf8')
            source, form = root/'module.1s', root/'form.ert'
            for case in cases:
                for member in ('bad', 'good'):
                    with self.subTest(rule=case['rule'], member=member):
                        text = ('Процедура Помощник77(А77)\nКонецПроцедуры\nПроцедура Проба77(А77, П77)\n'
                                + case[member] + '\nКонецПроцедуры\n')
                        source.write_bytes(text.replace('\n', '\r\n').encode('cp1251'))
                        originals = {p: p.read_bytes() for p in (source, form, md, project, stand)}
                        lint_code, lint = command('lint', source, '--dialog', form, '--metadata', md, '--format', 'json')
                        run_code, run = command('run', '--project', project, '--stand', stand, '--output-root', root/'runs')
                        result = json.loads((Path(run['run_dir'])/'run.json').read_text(encoding='utf8'))
                        stage = next(s for s in result['stages'] if s['stage'] == 'static')
                        self.assertEqual(stage['diagnostics'], lint['diagnostics'])
                        expected = [(case['rule'], case['level'], *case['position'])] if member == 'bad' else []
                        actual = [(d['rule'], d['severity'], d['line'], d['column']) for d in lint['diagnostics']]
                        self.assertEqual(actual, expected)
                        code = int(member == 'bad' and case['level'] == 'error')
                        self.assertEqual((lint_code, run_code), (code, code))
                        self.assertTrue(all(p.read_bytes() == value for p, value in originals.items()))
