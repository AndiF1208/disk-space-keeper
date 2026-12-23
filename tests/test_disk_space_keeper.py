import fcntl
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import disk_space_keeper as dsk  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOUR = 3600


class KeeperTest(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cache = os.path.join(self.tmp, 'cache')
        os.mkdir(self.cache)
        self.now = time.time()

    def make(self, name, age_hours, parent=None):
        path = os.path.join(parent or self.cache, name)
        os.mkdir(path)
        with open(os.path.join(path, 'data'), 'wb') as fh:
            fh.write(b'x' * 4096)
        stamp = self.now - age_hours * HOUR
        for p in (os.path.join(path, 'data'), path):
            os.utime(p, (stamp, stamp))
        return path

    def cfg(self, **overrides):
        cfg = dict(dsk.DEFAULT_CONFIG, volume=self.tmp, protected=[],
                   lock_file=os.path.join(self.tmp, 'lock'), log_file=os.path.join(self.tmp, 'log.jsonl'),
                   targets=[{'path': self.cache, 'mode': 'contents', 'min_age_hours': 24}])
        cfg.update(overrides)
        return cfg

    def run_keeper(self, cfg, free_fn, dry_run=False):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return dsk.run(cfg, dry_run, free_fn, now=self.now)

    def run_main(self, cfg, free_fn, *args):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(cfg, fh)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return dsk.main(['--config', cfg_path, *args], free_fn=free_fn)

    def test_no_action_above_threshold(self):
        old = self.make('old', 100)
        report = self.run_keeper(self.cfg(), lambda _: 50)
        self.assertTrue(os.path.exists(old))
        self.assertEqual(report['deleted'], [])
        self.assertEqual(report['exit'], dsk.EXIT_OK)

    def test_only_old_items_are_deleted(self):
        old, new = self.make('old', 100), self.make('new', 1)
        report = self.run_keeper(self.cfg(), lambda _: 10)
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))
        self.assertEqual([d['path'] for d in report['deleted']], [os.path.realpath(old)])

    def test_stops_at_target_oldest_first(self):
        paths = [self.make('a', 300), self.make('b', 200), self.make('c', 100)]

        def free(_):
            return 20 + 5 * sum(not os.path.exists(p) for p in paths)

        self.run_keeper(self.cfg(), free)
        self.assertEqual([os.path.exists(p) for p in paths], [False, False, True])

    def test_protected_path_is_refused(self):
        old = self.make('old', 100)
        report = self.run_keeper(self.cfg(protected=[self.cache]), lambda _: 10)
        self.assertTrue(os.path.exists(old))
        self.assertEqual(len(report['skipped']), 1)

    def test_home_and_root_are_refused(self):
        for path in ('/', '~'):
            with self.assertRaises(dsk.Refused):
                dsk.check_target(dsk.expand(path), [])

    def test_symlink_target_is_refused(self):
        old = self.make('old', 100)
        link = os.path.join(self.tmp, 'link')
        os.symlink(self.cache, link)
        cfg = self.cfg(targets=[{'path': link, 'mode': 'contents', 'min_age_hours': 0}])
        report = self.run_keeper(cfg, lambda _: 10)
        self.assertTrue(os.path.exists(old))
        self.assertEqual(report['skipped'][0]['reason'], 'target path contains a symlink')

    def test_symlinked_protected_entry_and_destination_are_refused(self):
        alias = os.path.join(self.tmp, 'alias')
        os.symlink(self.cache, alias)
        for protected in (alias, self.cache):
            with self.assertRaises(dsk.Refused):
                dsk.check_target(self.cache, [protected])

    def test_unreadable_candidate_is_kept(self):
        old = self.make('old', 100)
        os.chmod(old, 0)
        self.addCleanup(os.chmod, old, 0o700)
        if os.access(old, os.R_OK):
            self.skipTest('running as root')
        report = self.run_keeper(self.cfg(), lambda _: 10)
        self.assertTrue(os.path.lexists(old))
        self.assertEqual(report['deleted'], [])

    def test_lock_file_inside_target_is_a_config_error(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(self.cfg(lock_file=os.path.join(self.cache, 'lock')), fh)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', cfg_path]), dsk.EXIT_ERROR)

    def test_non_object_config_exits_5(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            fh.write('[]')
        with redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', cfg_path]), dsk.EXIT_ERROR)

    def test_deeply_nested_config_exits_5(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        depth = sys.getrecursionlimit() + 100
        with open(cfg_path, 'w') as fh:
            fh.write('{"volume":' + '[' * depth + 'null' + ']' * depth + '}')
        # Use the recursive decoder even on Python versions whose C decoder is iterative.
        with mock.patch.object(json.scanner, 'make_scanner', json.scanner.py_make_scanner):
            decoder = json.JSONDecoder()
        with mock.patch.object(json, 'load', side_effect=lambda fh: decoder.decode(fh.read())), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', cfg_path]), dsk.EXIT_ERROR)
        # Real decoder: newer Python versions parse this but cannot format it for the error message.
        for depth in (20000, 50000, 80000, 100000):
            with self.subTest(depth=depth), redirect_stderr(io.StringIO()):
                with open(cfg_path, 'w') as fh:
                    fh.write('{"targets":[' + '[' * depth + ']' * depth + ']}')
                self.assertEqual(dsk.main(['--config', cfg_path]), dsk.EXIT_ERROR)

    def test_free_space_error_exits_5(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(self.cfg(), fh)

        def broken(_):
            raise FileNotFoundError('no such volume')

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', cfg_path], free_fn=broken), dsk.EXIT_ERROR)

    def test_symlink_inside_target_is_unlinked_not_followed(self):
        keep = self.make('keep', 100, parent=self.tmp)
        link = os.path.join(self.cache, 'link')
        os.symlink(keep, link)
        stamp = self.now - 100 * HOUR
        os.utime(link, (stamp, stamp), follow_symlinks=False)
        self.run_keeper(self.cfg(), lambda _: 10)
        self.assertFalse(os.path.lexists(link))
        self.assertTrue(os.path.exists(os.path.join(keep, 'data')))

    def test_dry_run_deletes_nothing(self):
        old = self.make('old', 100)
        report = self.run_keeper(self.cfg(), lambda _: 10, dry_run=True)
        self.assertTrue(os.path.exists(old))
        self.assertEqual(len(report['deleted']), 1)

    def test_emergency_exit_code(self):
        report = self.run_keeper(self.cfg(), lambda _: 1)
        self.assertEqual(report['exit'], dsk.EXIT_EMERGENCY)

    def test_lock_held_exits_4(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(self.cfg(), fh)
        with open(os.path.join(self.tmp, 'lock'), 'w') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = dsk.main(['--config', cfg_path], free_fn=lambda _: 50)
        self.assertEqual(rc, dsk.EXIT_LOCKED)

    def test_main_writes_log_line(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(self.cfg(), fh)
        with redirect_stdout(io.StringIO()):
            rc = dsk.main(['--config', cfg_path], free_fn=lambda _: 50)
        self.assertEqual(rc, dsk.EXIT_OK)
        with open(os.path.join(self.tmp, 'log.jsonl')) as fh:
            self.assertEqual(json.loads(fh.readline())['exit'], dsk.EXIT_OK)

    def test_invalid_config_exits_5(self):
        cfg_path = os.path.join(self.tmp, 'config.json')
        with open(cfg_path, 'w') as fh:
            json.dump(self.cfg(threshold_gb=50, target_gb=30), fh)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', cfg_path]), dsk.EXIT_ERROR)

    def test_unusable_log_deletes_nothing(self):
        old = self.make('old', 100)
        rc = self.run_main(self.cfg(log_file=self.tmp), lambda _: 10)
        self.assertEqual(rc, dsk.EXIT_ERROR)
        self.assertTrue(os.path.exists(old))

    def test_unknown_key_and_relative_path_exit_5(self):
        target = {'path': 'cache', 'mode': 'contents', 'min_age_hours': 24}
        for wrong in ({'protect': []}, {'protected': ['Keep']}, {'targets': [target]}):
            with self.subTest(wrong):
                self.assertEqual(self.run_main(self.cfg(**wrong), lambda _: 50), dsk.EXIT_ERROR)

    def test_paths_must_expand_to_absolute_without_parent_components(self):
        alias = os.path.join(self.tmp, 'alias')
        os.symlink(self.cache, alias)
        with mock.patch('pwd.getpwnam', side_effect=KeyError):
            for path in ('~unknown-user/cache', os.path.join(alias, '..', 'cache')):
                with self.subTest(path=path):
                    target = dict(self.cfg()['targets'][0], path=path)
                    self.assertEqual(self.run_main(self.cfg(targets=[target]), lambda _: 10), dsk.EXIT_ERROR)

    def test_relative_config_argument_is_accepted(self):
        with open(os.path.join(self.tmp, 'config.json'), 'w') as fh:
            json.dump(self.cfg(), fh)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(dsk.main(['--config', 'config.json'], free_fn=lambda _: 50), dsk.EXIT_OK)

    def test_lock_and_log_inside_target_through_symlink_exit_5(self):
        link = os.path.join(self.tmp, 'link')
        os.symlink(self.make('sub', 1), link)
        for key in ('lock_file', 'log_file'):
            with self.subTest(key):
                cfg = self.cfg(**{key: os.path.join(link, 'file')})
                self.assertEqual(self.run_main(cfg, lambda _: 50), dsk.EXIT_ERROR)

    def test_lock_and_log_reject_protected_paths_config_and_fifos(self):
        config = os.path.join(self.tmp, 'config.json')
        alias = os.path.join(self.tmp, 'hardlink')
        with open(config, 'w'):
            pass
        os.link(config, alias)
        keep = self.make('keep', 100, parent=self.tmp)
        fifo = os.path.join(self.tmp, 'fifo')
        os.mkfifo(fifo)
        # A reader lets the test complete even if the logger opens the FIFO in blocking mode.
        self.addCleanup(os.close, os.open(fifo, os.O_RDONLY | os.O_NONBLOCK))
        for key in ('lock_file', 'log_file'):
            for index, path in enumerate((config, alias, os.path.join(keep, 'state'), fifo)):
                with self.subTest(key=key, path=path):
                    old = self.make('%s-%d' % (key, index), 100)
                    cfg = self.cfg(protected=[keep], **{key: path})
                    free = mock.Mock(return_value=10)
                    self.assertEqual(self.run_main(cfg, free), dsk.EXIT_ERROR)
                    free.assert_not_called()
                    self.assertTrue(os.path.exists(old))

    def test_volume_inside_target_exits_5_before_cleanup(self):
        old = self.make('old', 100)
        alias = os.path.join(self.tmp, 'alias')
        os.symlink(old, alias)
        for volume in (old, alias):
            with self.subTest(volume=volume):
                self.assertEqual(self.run_main(self.cfg(volume=volume), lambda _: 10), dsk.EXIT_ERROR)
                self.assertTrue(os.path.exists(old))

    def test_volume_through_link_inside_target_is_still_measured_after_cleanup(self):
        outside = os.path.join(self.tmp, 'outside')
        os.mkdir(outside)
        inner, alias = os.path.join(self.cache, 'inner'), os.path.join(self.tmp, 'alias')
        os.symlink(outside, inner)
        os.symlink(inner, alias)
        stamp = self.now - 100 * HOUR
        os.utime(inner, (stamp, stamp), follow_symlinks=False)

        def measure(path):
            os.stat(path)
            return 10

        self.assertEqual(self.run_main(self.cfg(volume=alias), measure), dsk.EXIT_OK)
        self.assertFalse(os.path.lexists(inner))

    def test_real_parent_of_symlinked_home_is_refused(self):
        link = os.path.join(self.tmp, 'link')
        os.symlink(self.make('home', 1), link)
        with mock.patch.dict(os.environ, HOME=link), self.assertRaises(dsk.Refused):
            dsk.check_target(self.cache, [])

    def test_case_variant_parent_of_symlinked_home_or_protected_path_is_refused(self):
        variant = os.path.join(self.tmp, 'CACHE')
        if not os.path.exists(variant):
            self.skipTest('case-sensitive file system')
        link = os.path.join(self.tmp, 'link')
        os.symlink(self.make('real', 1), link)
        for home, protected in ((link, []), (self.tmp, [link])):
            with self.subTest(protected=protected), mock.patch.dict(os.environ, HOME=home):
                with self.assertRaises(dsk.Refused):
                    dsk.check_target(variant, protected)

    def test_entry_changed_during_run_is_kept(self):
        first, second = self.make('first', 200), self.make('second', 100)

        def free(_):
            if not os.path.exists(first) and os.path.exists(second):
                os.utime(os.path.join(second, 'data'))
            return 10

        report = self.run_keeper(self.cfg(), free)
        self.assertTrue(os.path.exists(os.path.join(second, 'data')))
        self.assertEqual([d['path'] for d in report['deleted']], [first])
        self.assertEqual(report['errors'], [])

    def test_fresh_descendant_after_last_measurement_stops_deletion(self):
        listdir = os.listdir
        for name, create in (('file', lambda p: open(p, 'w').close()),
                             ('link', lambda p: os.symlink('data', p)),
                             ('directory', os.mkdir)):
            with self.subTest(name=name):
                old = self.make('old-' + name, 100)
                first_stat = os.stat(old)
                visits = 0

                def add_during_deletion(fd):
                    nonlocal visits
                    if os.path.samestat(first_stat, os.fstat(fd)):
                        visits += 1
                        if visits == 3:
                            # Add the descendant through the directory being deleted.
                            current = os.getcwd()
                            try:
                                os.fchdir(fd)
                                create(name)
                            finally:
                                os.chdir(current)
                    return sorted(listdir(fd))

                with mock.patch.object(dsk.os, 'listdir', side_effect=add_during_deletion):
                    report = self.run_keeper(self.cfg(), lambda _: 10)
                self.assertEqual(os.stat(old).st_ino, first_stat.st_ino)
                self.assertTrue(os.path.lexists(os.path.join(old, name)))
                self.assertFalse(os.path.exists(os.path.join(old, 'data')))
                self.assertIn(name, report['errors'][0]['error'])
                self.assertEqual(report['deleted'], [])
                self.assertEqual(report['exit'], dsk.EXIT_ERROR)
                self.assertEqual([e['path'] for e in report['errors']], [old])

    def test_contents_target_mount_is_skipped(self):
        old = self.make('old', 100)
        real_stat = os.stat

        def mounted_parent(path, *args, **kwargs):
            result = real_stat(path, *args, **kwargs)
            if path == '..' and 'dir_fd' in kwargs:
                return mock.Mock(st_dev=result.st_dev + 1)
            return result

        with mock.patch.object(dsk.os, 'stat', side_effect=mounted_parent):
            report = self.run_keeper(self.cfg(), lambda _: 10)
        self.assertTrue(os.path.exists(old))
        self.assertEqual([e['path'] for e in report['skipped']], [self.cache])
        self.assertEqual(report['exit'], dsk.EXIT_OK)

    def test_in_place_deletion_keeps_original_name_on_error_or_replacement(self):
        real_visit = dsk.visit
        for kind in ('file', 'directory'):
            for outcome in ('delete', 'young', 'error', 'replacement'):
                with self.subTest(kind=kind, outcome=outcome):
                    path = self.make(kind + '-' + outcome, 100)
                    if kind == 'file':
                        shutil.rmtree(path)
                        with open(path, 'w') as fh:
                            fh.write('original')
                        os.utime(path, (self.now - 100 * HOUR,) * 2)
                    st = os.stat(path)
                    ident = st.st_dev, st.st_ino

                    def during_visit(fd, name, volume, cutoff=None, expected=None):
                        if expected == ident:
                            if outcome == 'young' and cutoff is None:
                                self.assertEqual(name, os.path.basename(path))
                                os.utime(name, None, dir_fd=fd)
                            elif cutoff is not None:
                                self.assertEqual(name, os.path.basename(path))
                                if outcome == 'error':
                                    raise PermissionError('injected deletion failure')
                                if outcome == 'replacement':
                                    os.rename(path, path + '-saved')
                                    if kind == 'directory':
                                        os.mkdir(path)
                                    with open(os.path.join(path, 'data') if kind == 'directory' else path, 'w') as fh:
                                        fh.write('replacement')
                        return real_visit(fd, name, volume, cutoff, expected)

                    cfg = self.cfg(targets=[dict(path=path, mode='whole', min_age_hours=24)])
                    stderr = io.StringIO()
                    with mock.patch.object(dsk, 'visit', side_effect=during_visit), \
                            redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                        report = dsk.run(cfg, False, lambda _: 10, now=self.now)
                    self.assertFalse(any(n.startswith('.disk-space-keeper-') for n in os.listdir(self.cache)))
                    failed = outcome in ('error', 'replacement')
                    self.assertEqual(report['exit'], dsk.EXIT_ERROR if failed else dsk.EXIT_OK)
                    if failed:
                        self.assertIn(path, stderr.getvalue())
                        self.assertEqual([e['path'] for e in report['errors']], [path])
                        message = 'injected deletion failure' if outcome == 'error' else 'changed since it was checked'
                        self.assertIn(message, report['errors'][0]['error'])
                        self.assertEqual(report['deleted'], [])
                    else:
                        self.assertEqual([e['path'] for e in report['deleted']],
                                         [path] if outcome == 'delete' else [])
                    if outcome in ('young', 'error'):
                        self.assertEqual(os.stat(path).st_ino, ident[1])
                    elif outcome == 'replacement':
                        self.assertEqual(os.stat(path + '-saved').st_ino, ident[1])
                        self.assertNotEqual(os.stat(path).st_ino, ident[1])
                        with open(os.path.join(path, 'data') if kind == 'directory' else path) as fh:
                            self.assertEqual(fh.read(), 'replacement')
                    else:
                        self.assertFalse(os.path.lexists(path))

    def test_private_hardlinks_refused_before_cleanup_or_dry_run_write(self):
        keep = self.make('protected', 100, parent=self.tmp)
        source = os.path.join(keep, 'data')
        with open(source, 'rb') as fh:
            original = fh.read()
        for key in ('lock_file', 'log_file'):
            for dry in (False, True):
                with self.subTest(key=key, dry=dry):
                    alias = os.path.join(self.tmp, key + str(dry))
                    os.link(source, alias)
                    old = self.make(key + str(dry), 100)
                    free = mock.Mock(return_value=10)
                    args = ('--dry-run',) if dry else ()
                    self.assertEqual(self.run_main(self.cfg(protected=[keep], **{key: alias}),
                                                   free, *args), dsk.EXIT_ERROR)
                    free.assert_not_called()
                    self.assertTrue(os.path.exists(old))
                    with open(source, 'rb') as fh:
                        self.assertEqual(fh.read(), original)

    def test_partial_deletion_error_keeps_original_name(self):
        old = self.make('old', 100)
        blocked = os.path.join(old, 'z-blocked')
        with open(blocked, 'w') as fh:
            fh.write('kept')
        for path in (blocked, old):
            os.utime(path, (self.now - 100 * HOUR,) * 2)
        original = os.stat(old)
        unlink, listdir = os.unlink, os.listdir

        def refuse(path, *args, **kwargs):
            if path == 'z-blocked':
                raise PermissionError('injected undeletable child')
            return unlink(path, *args, **kwargs)

        stderr = io.StringIO()
        with mock.patch.object(dsk.os, 'unlink', side_effect=refuse), \
                mock.patch.object(dsk.os, 'listdir', side_effect=lambda fd: sorted(listdir(fd))), \
                redirect_stdout(io.StringIO()), redirect_stderr(stderr):
            report = dsk.run(self.cfg(), False, lambda _: 10, now=self.now)
        self.assertEqual(os.listdir(self.cache), ['old'])
        self.assertTrue(os.path.samestat(original, os.stat(old)))
        self.assertFalse(os.path.exists(os.path.join(old, 'data')))
        with open(blocked) as fh:
            self.assertEqual(fh.read(), 'kept')
        self.assertEqual(report['exit'], dsk.EXIT_ERROR)
        self.assertEqual(report['deleted'], [])
        self.assertEqual([e['path'] for e in report['errors']], [old])
        self.assertIn('injected undeletable child', report['errors'][0]['error'])
        self.assertIn(old, stderr.getvalue())

    def test_resolved_volume_and_private_parents_are_pinned(self):
        state = os.path.join(self.tmp, 'state')
        os.mkdir(state)
        keep = self.make('protected', 100, parent=self.tmp)
        old = self.make('old', 100)
        volume = os.path.join(self.tmp, 'volume-link')
        parent = os.path.join(self.tmp, 'state-link')
        os.symlink(self.tmp, volume)
        os.symlink(state, parent)
        cfg = self.cfg(volume=volume, protected=[keep],
                       lock_file=os.path.join(parent, 'lock'), log_file=os.path.join(parent, 'log'))
        load = dsk.load_config

        def retarget(*args, **kwargs):
            loaded = load(*args, **kwargs)
            os.unlink(volume)
            os.symlink(old, volume)
            os.unlink(parent)
            os.symlink(keep, parent)
            return loaded

        measured = []

        def free(fd):
            measured.append(os.fstat(fd))
            return 10

        with mock.patch.object(dsk, 'load_config', side_effect=retarget):
            self.assertEqual(self.run_main(cfg, free), dsk.EXIT_OK)
        self.assertTrue(all(os.path.samestat(st, os.stat(self.tmp)) for st in measured))
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isfile(os.path.join(state, 'log')))
        self.assertEqual(os.listdir(keep), ['data'])
        # Replacing a component of the resolved parent itself must fail closed.
        os.rename(state, state + '-saved')
        os.symlink(keep, state)
        with self.assertRaises(OSError):
            dsk.open_private(os.path.join(state, 'log'), os.O_WRONLY | os.O_APPEND)
        self.assertEqual(os.listdir(keep), ['data'])

    def test_volume_descriptor_survives_component_replaced_by_symlink(self):
        for regular in (False, True):
            with self.subTest(regular=regular):
                component = os.path.join(self.tmp, 'volume-' + str(regular))
                os.mkdir(component)
                volume = os.path.join(component, 'volume')
                if regular:
                    with open(volume, 'w'):
                        pass
                else:
                    os.mkdir(volume)
                original = os.stat(volume)
                old = self.make('old-' + str(regular), 100)
                replacement = os.path.join(old, 'volume')
                if regular:
                    with open(replacement, 'w'):
                        pass
                else:
                    os.mkdir(replacement)
                for path in (replacement, old):
                    os.utime(path, (self.now - 100 * HOUR,) * 2)
                measured = []

                def measure(fd):
                    # A pathname-based implementation loses the volume when old is deleted.
                    result = shutil.disk_usage(fd)
                    self.assertGreater(result.total, 0)
                    if isinstance(fd, int):
                        self.assertTrue(os.path.samestat(original, os.fstat(fd)))
                    measured.append(fd)
                    if len(measured) == 1:
                        os.rename(component, component + '-saved')
                        os.symlink(old, component)
                    return 10

                self.assertEqual(self.run_main(self.cfg(volume=volume), measure), dsk.EXIT_OK)
                with open(self.cfg()['log_file']) as fh:
                    report = json.loads(fh.readlines()[-1])
                self.assertEqual([entry['path'] for entry in report['deleted']], [old])
                self.assertFalse(os.path.exists(old))
                self.assertGreater(len(measured), 1)
                self.assertEqual(len(set(measured)), 1)
                with self.assertRaises(OSError):
                    os.fstat(measured[0])
                saved = component + '-saved/volume'
                self.assertTrue(os.path.samestat(original, os.stat(saved)))

    def test_volume_symlink_component_after_resolution_is_refused_before_measurement(self):
        component = os.path.join(self.tmp, 'volume-parent')
        os.mkdir(component)
        volume = os.path.join(component, 'volume')
        os.mkdir(volume)
        load = dsk.load_config

        def replace(*args, **kwargs):
            cfg = load(*args, **kwargs)
            os.rename(component, component + '-saved')
            os.symlink(component + '-saved', component)
            return cfg

        measure = mock.Mock(return_value=10)
        old = self.make('old', 100)
        with mock.patch.object(dsk, 'load_config', side_effect=replace):
            self.assertEqual(self.run_main(self.cfg(volume=volume), measure), dsk.EXIT_ERROR)
        measure.assert_not_called()
        self.assertTrue(os.path.exists(old))

    def test_first_measurement_failure_keeps_entries_and_does_not_log(self):
        old = self.make('old', 100)
        cfg = self.cfg()
        measure = mock.Mock(side_effect=OSError('first measurement failed'))
        self.assertEqual(self.run_main(cfg, measure), dsk.EXIT_ERROR)
        self.assertEqual(measure.call_count, 1)
        self.assertTrue(os.path.exists(old))
        with open(cfg['log_file']) as fh:
            self.assertEqual(fh.read(), '')

    def test_missing_volume_with_existing_parent_never_cleans_or_logs(self):
        for dry in (False, True):
            with self.subTest(dry=dry):
                old = self.make('old-missing-' + str(dry), 100)
                cfg = self.cfg(volume=os.path.join(self.tmp, 'missing-volume'))
                measure = mock.Mock(return_value=10)
                args = ('--dry-run',) if dry else ()
                self.assertEqual(self.run_main(cfg, measure, *args), dsk.EXIT_ERROR)
                measure.assert_not_called()
                self.assertTrue(os.path.exists(old))
                self.assertFalse(os.path.lexists(cfg['log_file']))
                self.assertFalse(os.path.lexists(cfg['lock_file']))

    def test_log_ancestor_replaced_by_symlink_does_not_create_protected_folders(self):
        for dry in (False, True):
            with self.subTest(dry=dry):
                state = os.path.join(self.tmp, 'state-' + str(dry))
                keep = self.make('protected-' + str(dry), 100, parent=self.tmp)
                data = os.path.join(keep, 'data')
                with open(data, 'rb') as fh:
                    original = fh.read()
                before = os.stat(keep)
                cfg = self.cfg(log_file=os.path.join(state, 'nested', 'log'), protected=[keep])
                changed = False

                def measure(_):
                    nonlocal changed
                    if not changed:
                        changed = True
                        os.rename(state, state + '-saved')
                        os.symlink(keep, state)
                    return 10

                args = ('--dry-run',) if dry else ()
                self.assertEqual(self.run_main(cfg, measure, *args), dsk.EXIT_ERROR)
                self.assertTrue(changed)
                self.assertEqual(os.listdir(keep), ['data'])
                self.assertEqual(os.stat(keep).st_mtime_ns, before.st_mtime_ns)
                with open(data, 'rb') as fh:
                    self.assertEqual(fh.read(), original)
                with open(os.path.join(state + '-saved', 'nested', 'log')) as fh:
                    self.assertEqual(fh.read(), '')

    def test_log_rechecked_after_hardlink_or_move_including_dry_run(self):
        for change in ('hardlink', 'move', 'parent-symlink'):
            for dry in (False, True):
                with self.subTest(change=change, dry=dry):
                    old = self.make('old-' + change + str(dry), 100)
                    state = os.path.join(self.tmp, change + str(dry))
                    os.mkdir(state)
                    log = os.path.join(state, 'log')
                    keep = self.make('keep-' + change + str(dry), 100, parent=self.tmp)
                    destination = os.path.join(keep, 'log')
                    with open(log, 'w') as fh:
                        fh.write('original\n')
                    cfg = self.cfg(log_file=log, protected=[keep])
                    cfg_path = os.path.join(self.tmp, 'config.json')
                    with open(cfg_path, 'w') as fh:
                        json.dump(cfg, fh)
                    changed = False

                    def measure(_):
                        nonlocal changed
                        if not changed:
                            changed = True
                            if change == 'hardlink':
                                os.link(log, destination)
                            elif change == 'move':
                                os.rename(log, destination)
                                with open(log, 'w') as fh:
                                    fh.write('replacement\n')
                            else:
                                os.rename(state, state + '-saved')
                                os.symlink(state + '-saved', state)
                        return 10

                    stderr = io.StringIO()
                    args = ['--config', cfg_path] + (['--dry-run'] if dry else [])
                    with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                        result = dsk.main(args, free_fn=measure)
                    self.assertEqual(result, dsk.EXIT_OK if change == 'move' else dsk.EXIT_ERROR)
                    self.assertEqual(bool(stderr.getvalue()), change != 'move')
                    self.assertEqual(os.path.exists(old), dry)
                    original = log if change == 'parent-symlink' else destination
                    with open(original) as fh:
                        self.assertEqual(fh.read(), 'original\n')
                    if change == 'move':
                        with open(log) as fh:
                            self.assertEqual(fh.readline(), 'replacement\n')
                            report = json.loads(fh.readline())
                            self.assertEqual(fh.read(), '')
                        self.assertEqual(report['dry_run'], dry)
                        self.assertEqual(report['exit'], dsk.EXIT_OK)
                        self.assertIn(old, [entry['path'] for entry in report['deleted']])
                    elif change == 'hardlink':
                        self.assertIn('not a regular file with exactly one hard link', stderr.getvalue())

    def test_root_identity_alias_is_refused_and_protects_every_descendant(self):
        alias = os.path.join(self.tmp, 'root-alias')
        os.mkdir(alias)
        samefile = os.path.samefile

        def root_alias(first, second):
            return samefile('/' if first == alias else first, '/' if second == alias else second)

        # Model a nonsymlink root alias even when /.vol is unavailable on the test host.
        with mock.patch.object(dsk.os.path, 'samefile', side_effect=root_alias):
            self.assertTrue(dsk.within(self.cache, alias))
            with self.assertRaisesRegex(dsk.Refused, 'target is the root'):
                dsk.check_target(alias, [])
            with self.assertRaisesRegex(dsk.Refused, 'overlaps protected'):
                dsk.check_target(self.cache, [alias])

    def test_unsearchable_target_is_an_error_and_missing_target_is_silent(self):
        lstat = os.lstat
        missing = dict(self.cfg()['targets'][0], path=os.path.join(self.tmp, 'missing'))

        def guarded_lstat(path, *args, **kwargs):
            if path == self.cache:
                raise PermissionError('parent is not searchable')
            return lstat(path, *args, **kwargs)

        cfg = self.cfg(targets=[missing, *self.cfg()['targets']])
        with mock.patch.object(dsk.os, 'lstat', side_effect=guarded_lstat):
            report = self.run_keeper(cfg, lambda _: 10)
        self.assertEqual([e['path'] for e in report['errors']], [self.cache])
        self.assertEqual(report['skipped'], [])
        self.assertEqual(report['exit'], dsk.EXIT_ERROR)

    def test_main_dry_run_keeps_old_entry(self):
        old = self.make('old', 100)
        self.assertEqual(self.run_main(self.cfg(), lambda _: 10, '--dry-run'), dsk.EXIT_OK)
        self.assertTrue(os.path.exists(old))

    def test_volume_is_opened_before_state_and_refuses_missing_or_replaced_leaf(self):
        load = dsk.load_config
        for change in ('missing', 'log-file', 'log-parent', 'vanished-file', 'file-link', 'directory-link'):
            for dry in (False, True):
                with self.subTest(change=change, dry=dry):
                    state = os.path.join(self.tmp, change + str(dry))
                    volume = os.path.join(self.tmp, 'volume-' + change + str(dry))
                    log = os.path.join(state, 'logs', 'log')
                    if change == 'log-file':
                        volume = log
                    elif change == 'log-parent':
                        volume = os.path.dirname(log)
                    elif change in ('vanished-file', 'file-link'):
                        with open(volume, 'w'):
                            pass
                    elif change == 'directory-link':
                        os.mkdir(volume)
                    old = self.make(change + str(dry), 100)
                    cfg = self.cfg(volume=volume, log_file=log, lock_file=os.path.join(state, 'locks', 'lock'))

                    def replace(*args, **kwargs):
                        loaded = load(*args, **kwargs)
                        if change == 'vanished-file':
                            os.unlink(volume)
                        elif change in ('file-link', 'directory-link'):
                            os.rename(volume, volume + '-saved')
                            os.symlink(volume + '-saved', volume)
                        return loaded

                    free = mock.Mock(return_value=10)
                    with mock.patch.object(dsk, 'load_config', side_effect=replace):
                        args = ('--dry-run',) if dry else ()
                        self.assertEqual(self.run_main(cfg, free, *args), dsk.EXIT_ERROR)
                    free.assert_not_called()
                    self.assertFalse(os.path.lexists(state))
                    self.assertTrue(os.path.exists(os.path.join(old, 'data')))
        # The filesystem root remains a valid volume even though it has no last component.
        self.assertEqual(self.run_main(self.cfg(volume='/'), lambda _: 50), dsk.EXIT_OK)

    def test_log_folder_created_once_under_lock_without_following_symlinks(self):
        mkdir, load = os.mkdir, dsk.load_config
        for change in ('held', 'unlocked', 'symlink'):
            with self.subTest(change=change):
                state = os.path.join(self.tmp, 'state-' + change)
                os.mkdir(state)
                keep = self.make('protected-' + change, 100, parent=self.tmp)
                before = os.stat(keep)
                log_dir = os.path.join(state, 'nested')
                cfg = self.cfg(log_file=os.path.join(log_dir, 'log'), protected=[keep])
                created = []

                def guarded_mkdir(path, *args, **kwargs):
                    if os.path.basename(path) == 'nested':
                        with open(cfg['lock_file'], 'rb') as probe:
                            with self.assertRaises(BlockingIOError):
                                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        created.append(path)
                    return mkdir(path, *args, **kwargs)

                def replace(*args, **kwargs):
                    loaded = load(*args, **kwargs)
                    if change == 'symlink':
                        os.rename(state, state + '-saved')
                        os.symlink(keep, state)
                    return loaded

                free = mock.Mock(return_value=50)
                with open(cfg['lock_file'], 'w') as held:
                    if change == 'held':
                        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with mock.patch.object(dsk.os, 'mkdir', side_effect=guarded_mkdir), \
                            mock.patch.object(dsk, 'load_config', side_effect=replace):
                        result = self.run_main(cfg, free)
                expected = {'held': dsk.EXIT_LOCKED, 'unlocked': dsk.EXIT_OK, 'symlink': dsk.EXIT_ERROR}
                self.assertEqual(result, expected[change])
                self.assertEqual(len(created), 1 if change == 'unlocked' else 0)
                self.assertEqual(os.path.isdir(log_dir), change == 'unlocked')
                if change != 'unlocked':
                    free.assert_not_called()
                self.assertEqual(os.listdir(keep), ['data'])
                self.assertEqual(os.stat(keep).st_mtime_ns, before.st_mtime_ns)

    def test_private_validation_failure_closes_lock_and_log_descriptors(self):
        open_fd, fstat = os.open, os.fstat
        for name, flags in (('lock', os.O_RDWR), ('log', os.O_WRONLY | os.O_APPEND)):
            for failure in ('fstat', 'hardlink', 'fifo'):
                with self.subTest(name=name, failure=failure):
                    path = os.path.join(self.tmp, name + '-' + failure)
                    if failure == 'fifo':
                        os.mkfifo(path)
                        self.addCleanup(os.close, open_fd(path, os.O_RDONLY | os.O_NONBLOCK))
                    else:
                        with open(path, 'w'):
                            pass
                        if failure == 'hardlink':
                            os.link(path, path + '-alias')
                    opened = []

                    def record(pathname, *args, **kwargs):
                        fd = open_fd(pathname, *args, **kwargs)
                        if pathname == os.path.basename(path):
                            opened.append(fd)
                        return fd

                    def validate(fd):
                        if failure == 'fstat' and fd in opened:
                            raise OSError('injected fstat failure')
                        return fstat(fd)

                    try:
                        with mock.patch.object(dsk.os, 'open', side_effect=record), \
                                mock.patch.object(dsk.os, 'fstat', side_effect=validate):
                            with self.assertRaises(OSError):
                                dsk.open_private(path, flags)
                        self.assertEqual(len(opened), 1)
                        with self.assertRaises(OSError):
                            fstat(opened[0])
                    finally:
                        for fd in opened:
                            try:
                                os.close(fd)
                            except OSError:
                                pass

    def test_disappearing_path_is_not_identical(self):
        child, parent = os.path.join(self.tmp, 'child'), os.path.join(self.tmp, 'parent')
        with open(parent, 'w'):
            pass
        os.link(parent, child)
        self.assertTrue(dsk.within(child, parent))
        stat_path = os.stat

        def disappear(path, *args, **kwargs):
            if path == child and os.path.lexists(child):
                os.unlink(child)
            return stat_path(path, *args, **kwargs)

        # An earlier existence check can succeed while the identity lookup loses the path.
        with mock.patch.object(dsk.os.path, 'exists', return_value=True), \
                mock.patch.object(dsk.os, 'stat', side_effect=disappear):
            self.assertFalse(dsk.within(child, parent))
        self.assertFalse(os.path.lexists(child))
        self.assertTrue(os.path.exists(parent))

    def test_direct_run_expands_home_volume(self):
        free = mock.Mock(return_value=50)
        with mock.patch.dict(os.environ, HOME=self.tmp):
            report = self.run_keeper(self.cfg(volume='~'), free)
        self.assertEqual(report['exit'], dsk.EXIT_OK)
        self.assertEqual(free.call_args_list, [mock.call(self.tmp), mock.call(self.tmp)])

    def test_old_folder_with_fresh_inner_file_is_kept(self):
        old = self.make('old', 100)
        os.utime(os.path.join(old, 'data'))
        self.run_keeper(self.cfg(), lambda _: 10)
        self.assertTrue(os.path.exists(old))

    def test_mode_whole_deletes_the_folder(self):
        old = self.make('old', 100)
        self.run_keeper(self.cfg(targets=[{'path': old, 'mode': 'whole', 'min_age_hours': 24}]), lambda _: 10)
        self.assertFalse(os.path.exists(old))

    def test_example_config_matches_defaults(self):
        with open(os.path.join(ROOT, 'config.example.json')) as fh:
            self.assertEqual(json.load(fh), dsk.DEFAULT_CONFIG)


if __name__ == '__main__':
    unittest.main()
