"""Prepare the public «Задача» demo and a single ERT for its three posting phases."""

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

from harness77.artifacts import build as build_ert
from harness77.ert_module import ErtError, extract_text
from harness77.md77 import build as build_md, read_module

from check import PUBLISHED_HASHES, REVISION


FIO_SHA256 = '096e1a05f871158b9ec5adaafa397adca87cee4aae8cd6f28f130080ac318b4a'
MODULE_ADDRESS = 'Документ.Тестовый1.МодульДокумента'
MODULE_FILE = Path('Документ/Тестовый1/МодульДокумента.1s')
ORIGINAL = 'Регистр.Товары.Количество = Количество;'
REGRESSION = 'Регистр.Товары.Количество = Количество * 2;'
ON_OPEN = re.compile(r'(?ms)^Процедура ПриОткрытии\(\)\r?\n.*?^КонецПроцедуры[^\r\n]*')


def sha256(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def write_report(path, report):
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')


def prepare(md, template, output):
    md_sha = PUBLISHED_HASHES['1Cv7.MD']
    if sha256(md) != md_sha:
        raise ValueError(f'Use 1Cv7.MD from malakhovua/1c77 at {REVISION}, BIN/Plugins/v77.')
    if sha256(template) != FIO_SHA256:
        raise ValueError(f'Use the FIO.ERT template with SHA-256 {FIO_SHA256}.')

    original = read_module(md, MODULE_ADDRESS)
    if original.count(ORIGINAL) != 1:
        raise ValueError('Expected exactly one original quantity assignment in Тестовый1.')
    regression_text = original.replace(ORIGINAL, REGRESSION, 1)

    native_check = Path(__file__).with_name('native-check.1s').read_text(encoding='utf-8').rstrip('\n')
    source, replacements = ON_OPEN.subn(lambda _: native_check, extract_text(template))
    if replacements != 1:
        raise ValueError('Expected exactly one ПриОткрытии procedure in the FIO template.')

    output.mkdir(exist_ok=False)
    source_file = output / 'check-from-fio.1s'
    source_file.write_bytes(source.encode('utf-8'))
    ert = output / 'check.ert'
    ert_result = build_ert(template, source_file, ert, encoding='utf-8')
    write_report(output / 'ert-build.json', ert_result)
    lint_path = output / 'ert-lint.json'
    lint = subprocess.run(
        [sys.executable, '-X', 'utf8', '-B', '-m', 'harness77', 'lint', str(ert),
         '--metadata', str(md), '--format', 'json', '--output', str(lint_path)],
        capture_output=True, encoding='utf-8', check=False,
    )
    if lint.returncode:
        raise ValueError(f'ERT lint failed. See {lint_path}. {lint.stderr.strip()}')
    lint_result = json.loads(lint_path.read_text(encoding='utf-8'))
    if lint_result['status'] != 'passed' or lint_result['diagnostics']:
        raise ValueError(f'The ERT has diagnostics. See {lint_path}.')

    baseline = output / 'baseline.MD'
    regression = output / 'regression.MD'
    fixed = output / 'fixed.MD'
    overrides = output / 'regression'
    override = overrides / MODULE_FILE
    override.parent.mkdir(parents=True)
    override.write_bytes(regression_text.encode('utf-8'))
    result = build_md(md, overrides, regression)
    write_report(output / 'regression-build.json', result)
    if ([item['file'] for item in result['changed']] != [MODULE_FILE.as_posix()]
            or result['changed_forms'] or read_module(regression, MODULE_ADDRESS) != regression_text):
        raise ValueError('Expected only the quantity assignment to change in regression.MD.')
    shutil.copyfile(md, baseline)
    shutil.copyfile(md, fixed)
    if sha256(md) != md_sha or sha256(baseline) != md_sha or sha256(fixed) != md_sha:
        raise ValueError('Baseline and fixed must match the published MD.')
    if sha256(template) != FIO_SHA256:
        raise ValueError('The FIO template changed during preparation.')

    phases = {}
    for path, status, receipts in ((baseline, 'passed', [3, 7]), (regression, 'failed', [6, 14]),
                                   (fixed, 'passed', [3, 7])):
        phases[path.stem] = {'md': path.name, 'md_sha256': sha256(path),
                             'expected_status': status, 'expected_receipts': receipts}
    manifest = {
        'upstream_revision': REVISION,
        'upstream_path': 'BIN/Plugins/v77',
        'upstream_md_sha256': md_sha,
        'upstream_dd_sha256': PUBLISHED_HASHES['1Cv7.DD'],
        'template_sha256': FIO_SHA256,
        'ert': ert.name,
        'ert_sha256': ert_result['output']['sha256'],
        'ert_module_sha256': ert_result['module_sha256'],
        'document_date': '2006-11-02',
        'marker': 'harness77-demo-posting.txt',
        'result': 'demo-result.txt',
        'platform_checked': False,
        'phases': phases,
    }
    write_report(output / 'manifest.json', manifest)
    print(output / 'manifest.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--md', type=Path, required=True, help='public 1Cv7.MD')
    parser.add_argument('--template', type=Path, required=True, help='the original FIO.ERT')
    parser.add_argument('--output', type=Path, required=True, help='new output directory')
    args = parser.parse_args()
    try:
        prepare(args.md.resolve(strict=True), args.template.resolve(strict=True), args.output.resolve())
    except (OSError, ValueError, ErtError) as error:
        parser.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
