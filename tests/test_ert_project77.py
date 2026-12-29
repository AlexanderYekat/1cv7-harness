"""№153. Только вымышленные CFB v3 и файловые операции внутри рабочей копии."""
from contextlib import redirect_stdout
import hashlib
import io
import json
import ntpath
import os
from pathlib import Path, PureWindowsPath
import stat
import struct
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from harness77 import artifacts, ert_module as ert, ert_project77 as projects, project_init77 as init
from harness77.config77 import load_project
from test_ert_dialog import CONTENTS, DIALOG, make_ert

WORKSPACE = Path(__file__).resolve().parents[1]
LIMITS = dict(open_timeout_s=11, calculation_timeout_s=23, cancel_timeout_s=3,
              shutdown_timeout_s=4, total_timeout_s=42.5)
EXAMPLES = (
    ('stock', 'report', 'demo-1', 'учебные/processing.ert', 'Остатки'),
    ('labels', 'processing', 'demo-1', 'report.ert', 'Этикетки'),
    ('summary', 'report', 'demo-2', 'учебные/сводка.ERT', 'Сводка'),
)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def snapshot(root):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
            for p in root.rglob('*')}


class ErtProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=WORKSPACE, prefix='h77-153-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.catalog = self.root / 'набор'
        (self.catalog / 'учебные').mkdir(parents=True)
        self.manifest = self.catalog / 'templates.json'
        self.out = self.root / 'чистый проект'
        self.items = []
        self.modules = {}
        self.templates = {}
        for key, purpose, profile, name, title in EXAMPLES:
            text = f'// {title} «Учебные»\nПроцедура ВыгрузкаЭ02()\r\n    Сообщить("{title}");\rКонецПроцедуры\n'
            self.modules[key] = text
            dialog = ert.encode_dialog(DIALOG.replace('&Набор Э0.2', title))
            data = make_ert(dialog, module=text)
            self.templates[key] = data
            (self.catalog / name).write_bytes(data)
            self.items.append(dict(id=key, purpose=purpose, profile=profile, path=name, sha256=sha(data)))
        self.selected = self.catalog / self.items[0]['path']
        self.save()

    def save(self):
        self.manifest.write_bytes(json.dumps({'schema_version': 1, 'templates': self.items},
                                             ensure_ascii=False).encode('utf-8'))

    def create(self, **changes):
        options = dict(catalog=self.catalog, purpose='report', profile='demo-1', directory=self.out,
                       project_id='example-153', **LIMITS)
        options.update(changes)
        return projects.initialize(**options)

    def cli_args(self, purpose, fmt='json'):
        args = ['--catalog', str(self.catalog), '--purpose', purpose, '--profile', 'demo-1',
                '--directory', str(self.out), '--id', 'example-153', '--format', fmt]
        for name, value in LIMITS.items():
            args.extend(['--' + name.replace('_', '-'), str(value)])
        return args

    def cli(self, purpose, fmt='json'):
        args = [sys.executable, '-B', '-X', 'utf8', '-m', 'harness77.ert_project77', *self.cli_args(purpose, fmt)]
        return subprocess.run(args, cwd=self.root, capture_output=True, encoding='utf-8',
                              env=dict(os.environ, PYTHONPATH=str(WORKSPACE / 'src')))

    def check_project(self, result, item):
        key = item['id']
        self.assertEqual((result['status'], result['exit_code'], result['reason']), ('created', 0, None))
        self.assertIs(result['launch_performed'], False)
        self.assertIs(result['platform_checked'], False)
        self.assertEqual(result['template_id'], key)
        self.assertEqual(result['purpose'], item['purpose'])
        self.assertEqual(result['profile'], item['profile'])
        self.assertEqual(result['directory'], str(self.out))
        self.assertEqual(result['project'], str(self.out / 'project.toml'))
        self.assertEqual(result['project_id'], 'example-153')
        selected = self.catalog / item['path']
        self.assertEqual(result['template'], {'path': str(selected), 'sha256': sha(self.templates[key])})
        self.assertEqual(result['inputs'], [
            dict(path=str(p), sha256=sha(p.read_bytes()), size_bytes=p.stat().st_size)
            for p in (selected, self.manifest)])
        names = {'template.ert', 'module.1s', 'project.toml'}
        self.assertEqual({p.name for p in self.out.iterdir()}, names | {'configuration'})
        self.assertEqual(result['directories'], ['configuration'])
        self.assertEqual(list((self.out / 'configuration').iterdir()), [])
        self.assertEqual(set(result['files']), names)
        for name in names:
            payload = (self.out / name).read_bytes()
            self.assertEqual(result['files'][name], dict(sha256=sha(payload), size_bytes=len(payload)))
        project = load_project(result['project'])
        self.assertEqual(project.project_id, 'example-153')
        self.assertEqual(project.deadlines_raw, LIMITS)
        self.assertEqual(project.configuration, self.out / 'configuration')
        self.assertEqual(project.template, self.out / 'template.ert')
        self.assertEqual(project.source, self.out / 'module.1s')
        self.assertEqual(project.encoding, 'utf-8')
        self.assertEqual(project.tests, ())
        self.assertEqual(project.template.read_bytes(), self.templates[key])
        self.assertFalse(project.template.samefile(selected))
        self.assertEqual(project.source.read_bytes(), self.modules[key].encode('utf-8'))
        profile = tomllib.loads(project.path.read_text(encoding='utf-8'))
        self.assertEqual(profile['schema_version'], 1)
        self.assertEqual(profile['build'], dict(template='template.ert', source='module.1s', encoding='utf-8'))
        self.assertEqual(profile['configuration'], dict(modules='configuration'))
        self.assertFalse(list(self.root.glob(init.PREFIX + '*')))

    def test_selection_by_purpose_and_profile_survives_reordering(self):
        original = list(self.items)
        for order in (original, list(reversed(original))):
            self.items = order
            self.save()
            before = snapshot(self.catalog)
            for item in original:
                with self.subTest(key=item['id'], first=order[0]['id']):
                    self.out = self.root / (order[0]['id'] + '-' + item['id'])
                    result = self.create(purpose=item['purpose'], profile=item['profile'])
                    self.check_project(result, item)
                    self.assertEqual(snapshot(self.catalog), before)

    def test_standalone_module_creates_both_and_reports_blocked(self):
        before = snapshot(self.catalog)
        for item in self.items[:2]:
            with self.subTest(purpose=item['purpose']):
                self.out = self.root / item['id']
                run = self.cli(item['purpose'])
                self.assertEqual(run.returncode, 0, run.stderr + run.stdout)
                self.check_project(json.loads(run.stdout), item)
                existing = snapshot(self.out)
                blocked = self.cli(item['purpose'])
                self.assertEqual(blocked.returncode, 2, blocked.stderr)
                report = json.loads(blocked.stdout)
                self.assertEqual((report['status'], report['exit_code']), ('blocked', 2))
                self.assertIn('уже существует', report['reason'])
                self.assertIs(report['launch_performed'], False)
                self.assertIs(report['platform_checked'], False)
                self.assertEqual(snapshot(self.out), existing)
        self.assertEqual(snapshot(self.catalog), before)
        self.assertFalse(list(self.root.glob(init.PREFIX + '*')))

    def test_text_result_and_hash_mismatch(self):
        created = self.cli('processing', 'text')
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertIn('labels', created.stdout)
        self.assertIn(self.items[1]['sha256'], created.stdout)
        self.assertIn('не выполнялись', created.stdout)
        self.out = self.root / 'не создавать'
        self.selected.write_bytes(self.templates['labels'])
        before = snapshot(self.root)
        blocked = self.cli('report', 'text')
        self.assertEqual(blocked.returncode, 2)
        self.assertIn('blocked', blocked.stderr)
        self.assertIn('SHA-256', blocked.stderr)
        self.assertEqual(snapshot(self.root), before)

    def check_streams(self, old, new, text):
        template = ert.CompoundFile(old)
        result = ert.CompoundFile(new)
        self.assertEqual(len(template.directory_entries), len(result.directory_entries))
        self.assertEqual(result.read_stream(result.directory_entries[3]), CONTENTS)
        for a, b in zip(template.directory_entries, result.directory_entries):
            end = 116 if a.object_type in (2, 5) else 128
            self.assertEqual(a.raw[:end], b.raw[:end], a.name)
            if a.object_type == 2:
                if a.name == ert.MODULE_STREAM:
                    self.assertEqual(ert.decompress_module(result.read_stream(b)), text.encode('cp1251'))
                else:
                    self.assertEqual(result.read_stream(b), template.read_stream(a), a.name)
        self.assertEqual(ert.decode_dialog(result.read_stream(result.directory_entries[2])),
                         ert.decode_dialog(template.read_stream(template.directory_entries[2])))

    def test_relocated_projects_build_twice_and_extract_without_catalog(self):
        for item in self.items[:2]:
            self.create(purpose=item['purpose'], directory=self.root / item['id'])
        self.catalog.rename(self.root / 'набор недоступен')
        clean = self.root / 'перенос'
        clean.mkdir()
        for item in self.items[:2]:
            key = item['id']
            with self.subTest(purpose=item['purpose']):
                directory = (self.root / key).rename(clean / key)
                before = snapshot(directory)
                project = load_project(directory / 'project.toml')
                expected = self.modules[key].replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\r\n')
                outputs = []
                for number in (1, 2):
                    output = clean / f'{key}-{number}.ert'
                    self.assertFalse(output.exists())
                    report = artifacts.build(project.template, project.source, output, encoding=project.encoding)
                    payload = output.read_bytes()
                    self.assertEqual(report['status'], 'passed')
                    self.assertIs(report['platform_checked'], False)
                    self.assertEqual(report['output']['sha256'], sha(payload))
                    self.assertEqual(report['module_sha256'], sha(expected.encode('cp1251')))
                    self.assertTrue(report['verification']['directory_metadata'])
                    self.assertTrue(report['verification']['other_streams'])
                    outputs.append((payload, report['output']['sha256']))
                self.assertEqual(*outputs)
                self.check_streams(self.templates[key], outputs[0][0], expected)
                readback = clean / (key + '.1s')
                extracted = artifacts.extract(output, readback)
                self.assertEqual(extracted['input']['sha256'], outputs[0][1])
                self.assertEqual(readback.read_bytes(), expected.encode('utf-8'))
                self.assertEqual(snapshot(directory), before)

    def test_build_uses_edited_local_module(self):
        before = snapshot(self.catalog)
        self.create(purpose='processing')
        project = load_project(self.out / 'project.toml')
        edited = self.modules['labels'] + '// Дополнение владельца\n'
        project.source.write_bytes(edited.encode('utf-8'))
        built = self.root / 'edited.ert'
        result = artifacts.build(project.template, project.source, built, encoding=project.encoding)
        self.assertEqual(result['source']['sha256'], sha(edited.encode('utf-8')))
        self.assertEqual(ert.extract_text(built), ert.normalize_newlines(edited))
        self.assertEqual(project.template.read_bytes(), self.templates['labels'])
        self.assertEqual(snapshot(self.catalog), before)

    def refused(self, reason, **changes):
        before = snapshot(self.root)
        with patch.object(init.tempfile, 'mkdtemp', side_effect=AssertionError('Запись начата до проверки входов')):
            with self.assertRaisesRegex((ValueError, OSError, ert.ErtError), reason):
                self.create(**changes)
        self.assertEqual(snapshot(self.root), before)

    def test_missing_catalog_manifest_empty_set_and_missing_template(self):
        self.refused('missing', catalog=self.root / 'missing')
        self.refused('каталог', catalog=self.manifest)
        self.manifest.unlink()
        self.refused('templates.json')
        items, self.items = self.items, []
        self.save()
        self.refused('Нет совместимого')
        self.items = items
        self.save()
        self.selected.unlink()
        self.refused('processing.ert')
        self.selected.mkdir()
        self.refused('обычный файл')

    def test_no_fallback_or_tie_break_by_order_name_or_hash(self):
        self.refused('Нет совместимого.*processing.*demo-2', purpose='processing', profile='demo-2')
        self.refused('Нет совместимого.*DEMO-1', profile='DEMO-1')
        self.items[2]['profile'] = 'demo-1'
        self.items[2]['sha256'] = '0' * 64
        for order in range(2):
            with self.subTest(order=order):
                self.items.reverse()
                self.save()
                self.refused('Неоднозначный.*stock, summary')

    def test_malformed_manifest_including_unselected_records(self):
        for raw in (b'', b'\xff', b'{', b'[]', b'{"schema_version":true,"templates":[]}',
                    b'{"schema_version":2,"templates":[]}', b'{"schema_version":1,"templates":{}}',
                    b'{"schema_version":1,"templates":[],"unknown":1}',
                    b'{"schema_version":1,"templates":[],"templates":[]}',
                    b'{"schema_version":1,"templates":[{"id":"x","id":"y"}]}'):
            with self.subTest(raw=raw):
                self.manifest.write_bytes(raw)
                self.refused('templates.json')
        valid = self.items[-1]
        for bad, reason in [(None, 'templates'), ({}, 'templates'), (dict(valid, extra=1), 'templates'),
                            (dict(valid, id='stock'), 'повторный id'), (dict(valid, id=''), 'template.id'),
                            (dict(valid, purpose='forms'), 'purpose'), (dict(valid, profile=1), 'profile'),
                            (dict(valid, sha256='X' * 64), 'SHA-256'), (dict(valid, sha256='00'), 'SHA-256')]:
            with self.subTest(record=bad):
                self.items[-1] = bad
                self.save()
                self.refused(reason)

    def test_forbidden_paths_and_external_aliases(self):
        outside = self.root / 'outside.ert'
        outside.write_bytes(self.selected.read_bytes())
        for name in ('../outside.ert', 'учебные/../../outside.ert', str(outside), '/root.ert',
                     r'C:\demo.ert', 'C:demo.ert', r'\\server\share\file.ert', r'..\outside.ert',
                     'demo.ert:other.ert', 'NUL.ert', 'bad./sample.ert', './sample.ert',
                     'a//sample.ert', '\x00.ert', 'template.md', '', None):
            with self.subTest(path=name):
                self.items[0]['path'] = name
                self.save()
                self.refused('path')
        linked = self.catalog / 'hardlink.ert'
        linked.hardlink_to(outside)
        self.items[0]['path'] = linked.name
        self.save()
        self.refused('жёстких ссылок')
        self.refused('локальный', catalog=r'\\server\share')
        self.refused('локальный', directory=r'\\server\share\project')

    def test_input_symlinks_and_dangling_output_link(self):
        outside = self.root / 'other'
        outside.mkdir()
        (outside / self.selected.name).write_bytes(self.selected.read_bytes())
        link = self.catalog / 'alias'
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f'ОС не разрешает создавать символические ссылки: {error}')
        self.items[0]['path'] = 'alias/' + self.selected.name
        self.save()
        self.refused('Ссылки')
        self.items[0]['path'] = EXAMPLES[0][3]
        self.save()
        self.out.symlink_to(self.root / 'absent', target_is_directory=True)
        self.refused('уже существует')
        self.assertTrue(self.out.is_symlink())
        self.assertFalse((self.root / 'absent').exists())

    def test_mapped_drives_block_both_paths_before_filesystem_access(self):
        windows = SimpleNamespace(name='nt', path=ntpath, fspath=os.fspath)
        before = snapshot(self.root)
        for remote in ('X:\\', 'Y:\\'):
            def drive_type(anchor):
                return 4 if anchor == remote else 3  # DRIVE_REMOTE / DRIVE_FIXED

            with self.subTest(remote=remote), patch.object(projects, 'os', windows), \
                    patch.object(projects, '_drive_type', side_effect=drive_type) as lookup, \
                    patch.object(projects, '_check_plain', side_effect=AssertionError('Доступ к диску')), \
                    patch.object(init.tempfile, 'mkdtemp', side_effect=AssertionError('Начата запись')):
                with self.assertRaisesRegex(ValueError, 'локальный.*' + remote[0]):
                    self.create(catalog=r'X:\catalog', directory=r'Y:\project')
                lookup.assert_any_call(remote)
        self.assertEqual(snapshot(self.root), before)

    def test_resolved_unc_catalog_and_destination_parent_block_before_use(self):
        resolve = Path.resolve
        for suspect in (self.catalog, self.out.parent):
            def redirected(path, *, strict=False):
                if path == suspect:
                    return PureWindowsPath(r'\\server\share\redirected')
                return resolve(path, strict=strict)

            with self.subTest(suspect=suspect), patch.object(Path, 'resolve', redirected), \
                    patch.object(projects, '_read_local', side_effect=AssertionError('Чтение набора')), \
                    patch.object(os.path, 'lexists', side_effect=AssertionError('Проверка сетевого выхода')):
                self.refused('локальный.*UNC')

    def test_link_attributes_block_reading_before_following_the_path(self):
        # Covers both OS branches even when Windows denies symlink creation.
        lstat = Path.lstat
        for suspect, mode, flags in ((self.selected, stat.S_IFLNK, 0),
                                     (self.selected.parent, stat.S_IFDIR, stat.FILE_ATTRIBUTE_REPARSE_POINT),
                                     (self.manifest, stat.S_IFLNK, 0)):
            def inspect(path):
                if path == suspect:
                    return SimpleNamespace(st_mode=mode, st_file_attributes=flags)
                return lstat(path)

            before = snapshot(self.root)
            with self.subTest(suspect=suspect), patch.object(Path, 'lstat', inspect):
                with self.assertRaisesRegex(ValueError, 'Ссылки'):
                    self.create()
            self.assertEqual(snapshot(self.root), before)

    def test_late_hardlink_with_identical_bytes_blocks_publication(self):
        original = snapshot(self.catalog)
        alias = self.root / 'foreign.ert'

        def add_link(profile):
            checked = load_project(profile)
            alias.hardlink_to(self.selected)
            return checked

        with patch.object(init, 'load_project', side_effect=add_link):
            with self.assertRaisesRegex(ValueError, 'жёстких ссылок'):
                self.create()
        self.assertTrue(alias.samefile(self.selected))
        self.assertEqual(snapshot(self.catalog), original)
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob(init.PREFIX + '*')))

    def test_swapped_valid_ert_is_rejected_before_decoding(self):
        self.selected.write_bytes(self.templates['labels'])
        with patch.object(projects, '_container', side_effect=AssertionError('До сверки SHA-256')):
            self.refused('stock.*SHA-256')

    def test_input_link_during_open_is_not_read(self):
        open_path, lstat = Path.open, Path.lstat
        for suspect in (self.manifest, self.selected):
            target = self.root / ('other-' + suspect.name)
            target.write_bytes(suspect.read_bytes())
            for number in (1, 2):
                for kind in ('redirect', 'same-object', 'hardlink', 'descriptor'):
                    self.out = self.root / f'{suspect.name}-{number}-{kind}'
                    before = snapshot(self.root)
                    alias = self.root / 'alias'
                    opens = 0
                    read = Mock()

                    def inspect(path):
                        if path == suspect and opens == number and kind in ('redirect', 'same-object'):
                            return SimpleNamespace(st_mode=stat.S_IFLNK)
                        return lstat(path)

                    def swap(path, mode='r', *args, **kwargs):
                        nonlocal opens
                        if mode == 'rb' and path == suspect:
                            opens += 1
                            if opens == number:
                                if kind == 'hardlink':
                                    alias.hardlink_to(path)
                                actual = target if kind in ('redirect', 'descriptor') else path
                                stream = open_path(actual, mode, *args, **kwargs)
                                read.side_effect = stream.read
                                stream.read = read
                                return stream
                        return open_path(path, mode, *args, **kwargs)

                    with self.subTest(name=suspect.name, number=number, kind=kind):
                        try:
                            with patch.object(Path, 'open', swap), patch.object(Path, 'lstat', inspect), \
                                    patch.object(init, '_rename_new') as rename:
                                with self.assertRaisesRegex((ert.ErtError, ValueError), suspect.name):
                                    self.create()
                                rename.assert_not_called()
                            self.assertEqual(opens, number)
                            read.assert_not_called()
                            if kind == 'hardlink':
                                self.assertTrue(alias.samefile(suspect))
                        finally:
                            alias.unlink(missing_ok=True)
                        self.assertEqual(snapshot(self.root), before)

    def test_input_replaced_before_reopen_even_with_identical_bytes(self):
        for suspect in (self.selected, self.manifest):
            self.out = self.root / ('output-' + suspect.name)
            replacement = self.root / 'replacement'
            replacement.write_bytes(suspect.read_bytes())
            identity = replacement.lstat()
            expected = {}

            def change(profile):
                project = load_project(profile)
                replacement.replace(suspect)
                expected.update(snapshot(self.catalog))
                return project

            with self.subTest(name=suspect.name), patch.object(init, 'load_project', side_effect=change):
                with self.assertRaisesRegex((ert.ErtError, ValueError), suspect.name):
                    self.create()
                self.assertTrue(os.path.samestat(suspect.lstat(), identity))
                self.assertEqual(snapshot(self.catalog), expected)
                self.assertEqual(list(self.root.iterdir()), [self.catalog])

    def test_bad_container_module_and_encoding_even_with_matching_hash(self):
        valid = self.templates['stock']
        compound = ert.CompoundFile(valid)
        bad_version = bytearray(valid)
        struct.pack_into('<H', bad_version, 26, 4)
        cases = [(b'not an ERT', 'CFB'), (bad_version, 'CFB v3'),
                 (compound.rebuild({1: b'broken'}), 'распаковать'),
                 (compound.rebuild({1: ert.compress_module(b'\x98')}), 'decode'),
                 (compound.rebuild({1: ert.compress_module(b' \r\n')}), 'пустой модуль'),
                 (compound.rebuild({1: ert.compress_module(b'//\x00')}), 'NUL')]
        for index, name in ((1, 'Unknown'), (2, ert.MODULE_STREAM)):
            changed = ert.CompoundFile(valid)
            entry = changed.directory_entries[index].raw
            encoded = (name + '\0').encode('utf-16le')
            entry[:64] = encoded.ljust(64, b'\0')
            struct.pack_into('<H', entry, 64, len(encoded))
            cases.append((changed.rebuild({}), 'ровно с одним потоком'))
        for raw, reason in cases:
            with self.subTest(reason=reason):
                self.selected.write_bytes(raw)
                self.items[0]['sha256'] = sha(raw)
                self.save()
                self.refused(reason)

    def test_invalid_request_deadlines_and_destination(self):
        for changes, reason in [({'purpose': 'headless'}, 'purpose'), ({'profile': ''}, 'profile'),
                                ({'profile': 'demo 1'}, 'profile'), ({'project_id': 'CON.foo'}, 'id'),
                                ({'project_id': '../bad'}, 'id'), ({'open_timeout_s': True}, 'open'),
                                ({'cancel_timeout_s': 0}, 'cancel'), ({'shutdown_timeout_s': -1}, 'shutdown'),
                                ({'calculation_timeout_s': float('nan')}, 'calculation'),
                                ({'total_timeout_s': float('inf')}, 'total'), ({'total_timeout_s': 40}, 'total'),
                                ({'directory': self.catalog / 'new'}, 'вне набора'),
                                ({'directory': self.root / 'missing' / 'new'}, 'missing')]:
            with self.subTest(changes=changes):
                self.refused(reason, **changes)

    def test_existing_project_directory_file_and_hardlink_are_preserved(self):
        self.create()
        (self.out / 'module.1s').write_bytes(b'// edited')
        self.refused('уже существует', purpose='processing')
        empty = self.root / 'empty'
        empty.mkdir()
        self.refused('уже существует', directory=empty)
        other = self.root / 'file'
        other.write_bytes(b'foreign')
        self.refused('уже существует', directory=other)
        alias = self.root / 'alias'
        alias.hardlink_to(other)
        self.refused('уже существует', directory=alias)
        self.assertTrue(alias.samefile(other))

    def test_change_of_either_input_after_staged_load_blocks_publication(self):
        for path, replacement in ((self.manifest, self.manifest.read_bytes() + b'\n'),
                                  (self.selected, self.templates['summary'])):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                expected = {}

                def change(profile):
                    checked = load_project(profile)
                    path.write_bytes(replacement)
                    expected.update(snapshot(self.catalog))
                    return checked

                with patch.object(init, 'load_project', side_effect=change):
                    with self.assertRaisesRegex(ert.ErtError, 'изменился.*' + path.name):
                        self.create()
                self.assertEqual(snapshot(self.catalog), expected)
                self.assertEqual(list(self.root.iterdir()), [self.catalog])
                path.write_bytes(original)

    def test_late_empty_destination_is_never_replaced(self):
        rename = init._rename_new
        before = snapshot(self.catalog)

        def compete(stage, target):
            target.mkdir()
            return rename(stage, target)

        with patch.object(init, '_rename_new', side_effect=compete), self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(snapshot(self.catalog), before)
        self.assertFalse(list(self.root.glob(init.PREFIX + '*')))

    def test_stage_name_conflict_keeps_foreign_file_or_directory_only(self):
        before = snapshot(self.catalog)
        mkdtemp = init.tempfile.mkdtemp
        for name in ('project.toml', 'template.ert', 'configuration'):
            def compete(**kwargs):
                stage = Path(mkdtemp(**kwargs))
                foreign = stage / name
                if name == 'configuration':
                    foreign.mkdir()
                else:
                    foreign.write_bytes(b'foreign')
                expected[stage] = snapshot(stage)
                return str(stage)

            expected = {}
            with self.subTest(name=name), patch.object(init.tempfile, 'mkdtemp', side_effect=compete):
                with self.assertRaisesRegex(FileExistsError, name):
                    self.create()
                stage, = expected
                self.assertEqual(snapshot(stage), expected[stage])
                self.assertFalse(self.out.exists())
                self.assertEqual(snapshot(self.catalog), before)

    def test_failed_fsync_removes_exclusively_opened_file(self):
        before = snapshot(self.root)
        with patch.object(init.os, 'fsync', side_effect=OSError('отказ fsync')):
            with self.assertRaisesRegex(OSError, 'отказ fsync'):
                self.create()
        self.assertEqual(snapshot(self.root), before)

    def test_replaced_stage_file_with_same_bytes_is_preserved(self):
        before = snapshot(self.catalog)
        foreign = self.root / 'foreign'
        foreign.write_bytes(self.templates['stock'])
        original = foreign.stat()

        def replace(profile):
            project = load_project(profile)
            foreign.replace(project.template)
            return project

        with patch.object(init, 'load_project', side_effect=replace):
            with self.assertRaisesRegex(ert.ErtError, 'временн'):
                self.create()
        stage, = self.root.glob(init.PREFIX + '*')
        path = stage / 'template.ert'
        self.assertEqual(list(stage.iterdir()), [path])
        self.assertTrue(os.path.samestat(path.stat(), original))
        self.assertEqual(path.read_bytes(), self.templates['stock'])
        self.assertEqual(snapshot(self.catalog), before)
        self.assertFalse(self.out.exists())

    def test_stage_bytes_changed_in_place_after_load_or_input_check(self):
        before = snapshot(self.root)
        read_local = projects._read_local

        def corrupt(path):
            original = path.lstat()
            with path.open('r+b') as stream:
                byte = stream.read(1)[0]
                stream.seek(0)
                stream.write(bytes([byte ^ 1]))
            self.assertTrue(os.path.samestat(path.lstat(), original))
            self.assertEqual(path.stat().st_size, original.st_size)

        for name in ('template.ert', 'module.1s', 'project.toml'):
            stage = None

            def after_load(profile):
                nonlocal stage
                project = load_project(profile)
                stage = profile.parent
                if name == 'template.ert':
                    corrupt(project.template)
                return project

            def after_inputs(path, expected=None):
                data = read_local(path, expected)
                if stage is not None and name != 'template.ert' and path == self.manifest:
                    corrupt(stage / name)
                return data

            with self.subTest(name=name), patch.object(init, 'load_project', side_effect=after_load), \
                    patch.object(projects, '_read_local', side_effect=after_inputs):
                with self.assertRaisesRegex(ert.ErtError, 'Перечитанные байты.*' + name):
                    self.create(directory=self.root / (name + '-project'))
                self.assertEqual(snapshot(self.root), before)

    def test_stage_identity_failure_aborts_and_cleans_confirmed_entries(self):
        lstat, fstat, write = Path.lstat, os.fstat, init._write
        for suspect in ('stage', 'configuration', 'module.1s'):
            failures = []

            def fail_once(path):
                if not failures:
                    failures.append(path)
                    raise OSError('сбой идентификации ' + suspect)

            def inspect(path):
                if ((suspect == 'stage' and path.name.startswith(init.PREFIX)) or
                        (suspect == 'configuration' and path.name == suspect)):
                    fail_once(path)
                return lstat(path)

            def checked_write(path, payload):
                if path.name != suspect:
                    return write(path, payload)

                def identify(fd):
                    fail_once(path)
                    return fstat(fd)

                with patch.object(os, 'fstat', side_effect=identify):
                    write(path, payload)

            before = snapshot(self.root)
            with self.subTest(suspect=suspect), patch.object(Path, 'lstat', inspect), \
                    patch.object(init, '_write', side_effect=checked_write):
                with self.assertRaisesRegex(OSError, 'сбой идентификации ' + suspect):
                    self.create()
                self.assertEqual(len(failures), 1)
                self.assertEqual(snapshot(self.root), before)

    def test_stage_unknown_file_identity_preserves_entry_and_reports_path(self):
        before = snapshot(self.catalog)
        write = init._write

        def failed_identity(path, data):
            if path.name == 'module.1s':
                with patch.object(os, 'fstat', side_effect=OSError('постоянный сбой fstat')):
                    write(path, data)
            else:
                write(path, data)

        with patch.object(init, '_write', side_effect=failed_identity):
            with self.assertRaisesRegex(OSError, 'постоянный сбой fstat') as raised:
                self.create()
        stage, = self.root.glob(init.PREFIX + '*')
        unknown = stage / 'module.1s'
        self.assertEqual(list(stage.iterdir()), [unknown])
        self.assertEqual(unknown.read_bytes(), b'')
        self.assertIn(str(unknown), str(raised.exception))
        self.assertFalse(self.out.exists())
        self.assertEqual(snapshot(self.catalog), before)

    def test_unidentified_directory_is_not_claimed_on_retry(self):
        before = snapshot(self.catalog)
        stat_path = Path.stat
        for name in ('stage', 'configuration'):
            for error in (FileNotFoundError, OSError):
                moved = self.root / f'{name}-{error.__name__}'
                foreign = self.root / 'foreign'
                foreign.mkdir()
                identity = foreign.lstat()
                replaced = None

                def fail(path, *, follow_symlinks=True):
                    nonlocal replaced
                    if replaced is None and not follow_symlinks and (
                            path.name.startswith(init.PREFIX) if name == 'stage' else path.name == name):
                        replaced = path
                        path.rename(moved)
                        foreign.rename(path)
                        raise error('сбой регистрации')
                    return stat_path(path, follow_symlinks=follow_symlinks)

                with self.subTest(name=name, error=error.__name__), patch.object(Path, 'stat', fail):
                    with self.assertRaisesRegex(error, 'сбой регистрации') as raised:
                        self.create()
                    self.assertTrue(replaced.is_dir())
                    self.assertTrue(os.path.samestat(replaced.lstat(), identity))
                    self.assertEqual(list(replaced.iterdir()), [])
                    self.assertEqual(list(moved.iterdir()), [])
                    if name == 'configuration':
                        self.assertEqual(list(replaced.parent.iterdir()), [replaced])
                    self.assertIn(str(replaced), str(raised.exception))
                    self.assertIn('очист', str(raised.exception))
                    self.assertFalse(self.out.exists())
                    self.assertEqual(snapshot(self.catalog), before)

    def test_stage_unknown_directory_identity_is_reported_without_removal(self):
        before = snapshot(self.catalog)
        lstat = Path.lstat
        for name in ('stage', 'configuration'):
            unknown = None

            def unavailable(path):
                nonlocal unknown
                if unknown is None and (path.name.startswith(init.PREFIX) if name == 'stage'
                                        else path.name == 'configuration'):
                    unknown = path
                if path == unknown:
                    raise OSError('постоянный сбой lstat')
                return lstat(path)

            with self.subTest(name=name), patch.object(Path, 'lstat', unavailable):
                with self.assertRaisesRegex(OSError, 'постоянный сбой lstat') as raised:
                    self.create()
                self.assertIn(str(unknown), str(raised.exception))
                self.assertIn('очист', str(raised.exception))
                self.assertEqual(list(unknown.iterdir()), [])
                if name == 'configuration':
                    self.assertEqual(list(unknown.parent.iterdir()), [unknown])
                self.assertFalse(self.out.exists())
                self.assertEqual(snapshot(self.catalog), before)

    def test_stage_replaced_directory_survives_failure_after_registration(self):
        before = snapshot(self.catalog)
        foreign = self.root / 'foreign'
        foreign.mkdir()
        original = foreign.lstat()

        def replace(profile):
            config = load_project(profile).configuration
            config.rename(self.root / 'moved')
            foreign.rename(config)
            raise OSError('ошибка загрузки профиля')

        with patch.object(init, 'load_project', side_effect=replace):
            with self.assertRaisesRegex(OSError, 'ошибка загрузки профиля') as raised:
                self.create()
        stage, = self.root.glob(init.PREFIX + '*')
        config = stage / 'configuration'
        self.assertIn(str(config), str(raised.exception))
        self.assertEqual(list(stage.iterdir()), [config])
        self.assertTrue(os.path.samestat(config.lstat(), original))
        self.assertFalse(self.out.exists())
        self.assertEqual(snapshot(self.catalog), before)

    def test_stage_foreign_entry_and_write_error_report_cleanup_failure(self):
        before = snapshot(self.catalog)
        write = init._write

        def fail(path, data):
            write(path, data)
            if path.name == 'template.ert':
                (path.parent / 'foreign').write_bytes(b'keep')
                raise OSError('ошибка записи шаблона')

        with patch.object(init, '_write', side_effect=fail):
            with self.assertRaisesRegex(OSError, 'ошибка записи шаблона') as raised:
                self.create()
        stage, = self.root.glob(init.PREFIX + '*')
        self.assertIn('очист', str(raised.exception))
        self.assertIn(str(stage), str(raised.exception))
        self.assertEqual(list(stage.iterdir()), [stage / 'foreign'])
        self.assertEqual((stage / 'foreign').read_bytes(), b'keep')
        self.assertFalse(self.out.exists())
        self.assertEqual(snapshot(self.catalog), before)

    def test_stage_link_blocks_read_and_profile_load(self):
        # Model link attributes even where creating a Windows symlink requires privileges.
        lstat, open_path, write = Path.lstat, Path.open, init._write
        before = snapshot(self.catalog)
        target = self.root / 'foreign'
        target.write_bytes(b'foreign')
        for name, mode, flags in (('module.1s', stat.S_IFLNK, 0),
                                  ('project.toml', stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT)):
            links = {}
            reads = []

            def substitute(path, payload):
                write(path, payload)
                if path.name == 'template.ert':
                    replaced = path.parent / name
                    info = lstat(replaced)
                    links[replaced] = SimpleNamespace(st_mode=mode, st_file_attributes=flags,
                                                      st_dev=info.st_dev, st_ino=info.st_ino, st_nlink=1)

            def inspect(path):
                return links[path] if path in links else lstat(path)

            def observe(path, *args, **kwargs):
                if path in links:
                    reads.append(path)
                    return open_path(target, *args, **kwargs)
                return open_path(path, *args, **kwargs)

            with self.subTest(name=name), patch.object(init, '_write', side_effect=substitute), \
                    patch.object(Path, 'lstat', inspect), patch.object(Path, 'open', observe), \
                    patch.object(init, 'load_project', wraps=load_project) as load:
                with self.assertRaises(ert.ErtError) as raised:
                    self.create()
                self.assertEqual(reads, [])
                load.assert_not_called()
                self.assertIn('временн', str(raised.exception))
                link, = links
                self.assertEqual(list(link.parent.iterdir()), [link])
                self.assertEqual(target.read_bytes(), b'foreign')
                self.assertFalse(self.out.exists())
                self.assertEqual(snapshot(self.catalog), before)

    def test_stage_replacement_between_lstat_and_open_is_not_read(self):
        before = snapshot(self.catalog)
        foreign = self.root / 'foreign'
        foreign.write_bytes(b'keep')
        original = foreign.lstat()
        open_path = Path.open
        read = Mock(side_effect=AssertionError('Прочитан чужой файл'))

        def swap(path, mode='r', *args, **kwargs):
            if mode == 'rb' and path.name == 'module.1s' and path.parent.name.startswith(init.PREFIX):
                foreign.replace(path)
                stream = open_path(path, mode, *args, **kwargs)
                stream.read = read
                return stream
            return open_path(path, mode, *args, **kwargs)

        with patch.object(Path, 'open', swap), patch.object(init, 'load_project') as load:
            with self.assertRaisesRegex(ert.ErtError, 'временн.*module.1s'):
                self.create()
            read.assert_not_called()
            load.assert_not_called()
        stage, = self.root.glob(init.PREFIX + '*')
        path = stage / 'module.1s'
        self.assertEqual(list(stage.iterdir()), [path])
        self.assertTrue(os.path.samestat(path.lstat(), original))
        self.assertEqual(path.read_bytes(), b'keep')
        self.assertFalse(self.out.exists())
        self.assertEqual(snapshot(self.catalog), before)

    def test_profile_second_open_does_not_read_link_target(self):
        open_path, lstat = Path.open, Path.lstat
        before = snapshot(self.catalog)
        target = self.root / 'foreign.toml'
        target.write_bytes(b'platform=5\n')
        original = snapshot(self.root)
        opens = []
        read = Mock()

        def swap(path, mode='r', *args, **kwargs):
            if mode == 'rb' and path.name == 'project.toml':
                opens.append(path)
                if len(opens) == 2:
                    stream = open_path(target, mode, *args, **kwargs)
                    read.side_effect = stream.read
                    stream.read = read
                    return stream
            return open_path(path, mode, *args, **kwargs)

        def inspect(path):
            if len(opens) == 2 and path == opens[-1]:
                return SimpleNamespace(st_mode=stat.S_IFLNK)
            return lstat(path)

        with patch.object(Path, 'open', swap), patch.object(Path, 'lstat', inspect), \
                patch.object(init, '_rename_new') as rename:
            with self.assertRaises((ert.ErtError, ValueError)) as raised:
                self.create()
            rename.assert_not_called()
        self.assertEqual(len(opens), 2)
        read.assert_not_called()
        profile = opens[-1]
        self.assertIn(str(profile), str(raised.exception))
        self.assertEqual(list(profile.parent.iterdir()), [profile])
        self.assertEqual(snapshot(self.catalog), before)
        self.assertEqual(snapshot(self.root)[target.name], original[target.name])
        self.assertFalse(self.out.exists())

    def test_profile_corruption_on_second_open_returns_blocked_json(self):
        before = snapshot(self.root)
        open_path = Path.open
        opens = []

        def corrupt(path, mode='r', *args, **kwargs):
            if mode == 'rb' and path.name == 'project.toml':
                opens.append(path)
                if len(opens) == 2:
                    identity = path.lstat()
                    path.write_bytes(b'schema_version=1\nplatform=5\n[project]\nid="demo"\n[build]\n')
                    self.assertTrue(os.path.samestat(path.lstat(), identity))
            return open_path(path, mode, *args, **kwargs)

        output = io.StringIO()
        with patch.object(Path, 'open', corrupt), redirect_stdout(output), \
                patch.object(init, '_rename_new') as rename:
            code = projects.main(self.cli_args('processing'))
            rename.assert_not_called()
        self.assertEqual(len(opens), 2)
        report = json.loads(output.getvalue())
        self.assertEqual((code, report['exit_code'], report['status']), (2, 2, 'blocked'))
        self.assertIn('project.toml', report['reason'])
        self.assertIs(report['platform_checked'], False)
        self.assertIs(report['launch_performed'], False)
        self.assertEqual(snapshot(self.root), before)

    def test_profile_validator_structure_error_returns_blocked_json(self):
        before = snapshot(self.root)
        output = io.StringIO()
        with patch.object(init, 'load_project', side_effect=AttributeError('platform.get')), \
                redirect_stdout(output), patch.object(init, '_rename_new') as rename:
            code = projects.main(self.cli_args('report'))
            rename.assert_not_called()
        report = json.loads(output.getvalue())
        self.assertEqual((code, report['exit_code'], report['status']), (2, 2, 'blocked'))
        self.assertRegex(report['reason'], 'project.toml.*platform.get')
        self.assertIs(report['platform_checked'], False)
        self.assertIs(report['launch_performed'], False)
        self.assertEqual(snapshot(self.root), before)

    def test_write_failure_and_readback_corruption_clean_only_own_stage(self):
        sibling = self.root / (init.PREFIX + 'foreign')
        sibling.mkdir()
        (sibling / 'module.1s').write_bytes(b'foreign')
        before = snapshot(self.root)
        write = init._write

        def broken(path, data):
            write(path, data)
            if path.name == 'template.ert':
                if fail:
                    raise OSError('ошибка записи')
                path.write_bytes(b'corrupt')

        for fail, reason in ((True, 'ошибка записи'), (False, 'Перечитанные байты.*template.ert')):
            with self.subTest(fail=fail), patch.object(init, '_write', side_effect=broken):
                with self.assertRaisesRegex((OSError, ert.ErtError), reason):
                    self.create()
                self.assertEqual(snapshot(self.root), before)


if __name__ == '__main__':
    unittest.main()
