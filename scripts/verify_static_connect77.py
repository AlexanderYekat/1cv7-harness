"""Check a bundled lint connection in a fresh local Git clone with one ERT."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


def verify(output, wheel, previous_wheel=None):
    output, wheel = output.resolve(), wheel.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=False)
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONHOME', 'PYTHONPATH', 'HARNESS77_LOCAL_CONFIG')}
    env.update(PIP_NO_INDEX='1', PIP_DISABLE_PIP_VERSION_CHECK='1', PYTHONIOENCODING='utf-8')

    def run(*args, cwd=output, expected=0):
        result = subprocess.run(list(map(str, args)), cwd=cwd, env=env, capture_output=True, timeout=180)
        if result.returncode != expected:
            raise RuntimeError(f'{args}: expected {expected}, got {result.returncode}\n' +
                               (result.stdout + result.stderr).decode('utf-8', errors='replace'))
        return result.stdout

    def install(name, package):
        venv = output / name
        python = venv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        run(sys.executable, '-I', '-m', 'venv', '--without-pip', venv)
        run(sys.executable, '-I', '-m', 'pip', '--isolated', '--python', python, 'install',
            '--no-deps', '--no-index', package)
        return [python, '-I', '-B', '-m', 'harness77']

    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    cli = install('current', wheel)
    repo = output / 'consumer'
    name = Path('Обработки') / 'Расчёт суммы.ert'
    (repo / name).parent.mkdir(parents=True)
    template = Path(__file__).resolve().parents[1] / 'examples/full-cycle/form.ert'
    broken = 'Процедура Проба77()\n    А77 = ;\nКонецПроцедуры\n'
    for phase, code in [('broken', broken), ('fixed', broken.replace('= ;', '= 1;'))]:
        source = output / (phase + '.1s')
        source.write_text(code, encoding='utf-8')
        run(*cli, 'build', '--template', template, '--source', source, '--output', output / (phase + '.ert'))
    shutil.copyfile(output / 'broken.ert', repo / name)
    git = ['git', '-c', 'user.name=harness77 fixture', '-c', 'user.email=harness77@example.invalid',
           '-c', 'commit.gpgSign=false', '-c', 'core.hooksPath=' + str(output / 'empty-hooks')]
    run(*git, 'init', '-q', cwd=repo)
    run(*git, 'add', '--', name, cwd=repo)
    run(*git, 'commit', '-qm', 'One external processing file', cwd=repo)
    summary = {'wheel': wheel.name, 'sha256': digest(wheel), 'platform': sys.platform,
               'python': sys.version.split()[0],
               'input_revision': run(*git, 'rev-parse', 'HEAD', cwd=repo).decode().strip()}
    if previous_wheel is not None:
        previous_wheel = previous_wheel.resolve(strict=True)
        previous = install('previous', previous_wheel)
        before = json.loads(run(*previous, 'connect', '--directory', repo, '--wheel', previous_wheel,
                                '--bundle', '--format', 'json', expected=2))
        assert before['status'] == 'blocked' and 'stand' in before['reason'], before
        assert not run(*git, 'status', '--porcelain', cwd=repo)
        summary['previous'] = {'wheel': previous_wheel.name, 'sha256': digest(previous_wheel), 'connect': before}

    run(*cli, 'connect', '--directory', repo, '--lint', name, '--wheel', wheel, '--bundle')
    run(*git, 'add', '--', 'AGENTS.md', 'harness77.txt', '.harness77', cwd=repo)
    run(*git, 'commit', '-qm', 'Connect the bundled linter', cwd=repo)
    clone = output / 'чистый клон'
    run(*git, 'clone', '-q', '--no-local', repo, clone)
    assert not (clone / '.harness77/cache').exists() and not run(*git, 'status', '--porcelain', cwd=clone)
    assert digest(clone / name) == digest(output / 'broken.ert')
    status = json.loads(run(sys.executable, clone / '.harness77/launch.py', 'status', '--format', 'json'))
    assert status['bindings'] == {'lint': str(clone / name)} and status['source'] == 'bundled-wheel'
    assert status['status'] == 'unprepared' and status['base'] is None
    line, = [s for s in (clone / 'AGENTS.md').read_text(encoding='utf-8').splitlines()
             if s.startswith('python .harness77/launch.py lint ')]
    summary.update(command=line, connected_revision=run(*git, 'rev-parse', 'HEAD', cwd=clone).decode().strip(),
                   phases={})
    _, *command = shlex.split(line)
    report_path = clone / command[command.index('--output') + 1]
    for phase, expected in [('broken', 1), ('fixed', 0), ('repeat', 0)]:
        if phase == 'fixed':
            shutil.copyfile(output / 'fixed.ert', clone / name)
        original = digest(clone / name)
        run(sys.executable, *command, cwd=clone, expected=expected)
        report = json.loads(report_path.read_bytes())
        assert report == json.loads(run(*cli, 'lint', clone / name, '--format', 'json', expected=expected))
        assert report['status'] == ('failed' if expected else 'passed') and report['modules'] == 1
        found = [(d['rule'], d['severity'], d['line'], d['column']) for d in report['diagnostics']]
        assert found == ([('L7718', 'error', 2, 9)] if expected else [])
        assert original == digest(clone / name)
        evidence = output / (phase + '.json')
        shutil.copyfile(report_path, evidence)
        summary['phases'][phase] = {'status': report['status'], 'exit_code': expected,
                                    'input_sha256': original, 'report': evidence.name}
    summary['status'] = 'passed'
    result = output / 'verification.json'
    result.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(result)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--wheel', type=Path, required=True)
    parser.add_argument('--previous-wheel', type=Path)
    verify(**vars(parser.parse_args()))
