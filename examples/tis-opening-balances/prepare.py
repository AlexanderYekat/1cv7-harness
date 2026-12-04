"""Prepare one unchanged ERT and three MD phases for a ТиС 9.2 posting check."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


REVISION = '14a0e539272351779ffa3f0b046c0f0d890c158b'
MD_SHA256 = 'e6e0097e29177f621aa709fe4a1d8abf0411d5c68a4b79fa37606312f0d6580e'
MODULE_ADDRESS = 'Документ.ВводОстатковТМЦ.МодульДокумента'
MODULE_FILE = Path('Документ/ВводОстатковТМЦ/МодульДокумента.1s')
ORIGINAL = 'РегОстатки.Количество   = КоличествоБазовое;'
REGRESSION = 'РегОстатки.Количество   = Количество;'


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def invoke(*arguments):
    return subprocess.run(
        [sys.executable, '-X', 'utf8', '-B', '-m', 'harness77', *map(str, arguments)],
        capture_output=True, encoding='utf-8', check=False,
    )


def output_of(*arguments, receipt=None):
    result = invoke(*arguments)
    if receipt is not None:
        receipt.write_text(result.stdout, encoding='utf-8')
    if result.returncode:
        raise ValueError((result.stdout + '\n' + result.stderr).strip())
    return result.stdout


def prepare(md, template, output):
    if sha256(md) != MD_SHA256:
        raise ValueError(f'Use 1cv7-tis-1007.md from rf-bessome/1cv7-tis at {REVISION}.')
    template_sha = sha256(template)
    source = Path(__file__).with_name('check.1s')
    source_sha = sha256(source)
    original = output_of('md-read', md, MODULE_ADDRESS)
    if original.count(ORIGINAL) != 1:
        raise ValueError('Expected exactly one stock movement assignment in the upstream module.')

    output.mkdir(exist_ok=False)
    ert = output / 'check.ert'
    output_of('build', '--template', template, '--source', source, '--encoding', 'utf-8',
              '--output', ert, receipt=output / 'ert-build.json')
    lint = output / 'ert-lint.json'
    output_of('lint', ert, '--metadata', md, '--format', 'json', '--output', lint)
    lint_result = json.loads(lint.read_text(encoding='utf-8'))
    if lint_result['status'] != 'passed' or lint_result['diagnostics']:
        raise ValueError('The generated ERT has diagnostics. See ert-lint.json.')

    baseline = output / 'baseline.MD'
    shutil.copyfile(md, baseline)
    for phase, code in (('regression', original.replace(ORIGINAL, REGRESSION, 1)),
                        ('fixed', original)):
        modules = output / phase
        override = modules / MODULE_FILE
        override.parent.mkdir(parents=True)
        override.write_text(code, encoding='utf-8', newline='\n')
        candidate = output / f'{phase}.MD'
        result = json.loads(output_of(
            'md-build', '--template', md, '--modules', modules, '--output', candidate,
            receipt=output / f'{phase}-build.json',
        ))
        expected_files = [MODULE_FILE.as_posix()] if phase == 'regression' else []
        if [item['file'] for item in result['changed']] != expected_files:
            raise ValueError(f'Unexpected module changes in {phase}.')
        if output_of('md-read', candidate, MODULE_ADDRESS) != code:
            raise ValueError(f'The extracted {phase} module differs from its requested source.')

    phases = {name: sha256(output / f'{name}.MD') for name in ('baseline', 'regression', 'fixed')}
    if phases['baseline'] != MD_SHA256 or phases['fixed'] != MD_SHA256 or phases['regression'] == MD_SHA256:
        raise ValueError('The three MD hashes do not match the regression contract.')
    if sha256(md) != MD_SHA256 or sha256(template) != template_sha or sha256(source) != source_sha:
        raise ValueError('An input changed during preparation.')

    manifest = {
        'upstream_revision': REVISION,
        'upstream_md_sha256': MD_SHA256,
        'template_sha256': template_sha,
        'test_source_sha256': source_sha,
        'test_ert_sha256': sha256(ert),
        'platform_checked': False,
        'phases': {
            name: {
                'md_sha256': phase_sha,
                'expected_status': 'failed' if name == 'regression' else 'passed',
                'expected_movements': [3, 4] if name == 'regression' else [6, 12],
            }
            for name, phase_sha in phases.items()
        },
    }
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + '\n'
    (output / 'manifest.json').write_text(payload, encoding='utf-8')
    print(payload, end='')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--md', type=Path, required=True)
    parser.add_argument('--template', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        prepare(args.md.resolve(strict=True), args.template.resolve(strict=True), args.output.resolve())
    except (OSError, ValueError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
