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
                fresh = os.path.join(old, name)
                first_stat = os.stat(old)
                visits = 0

                def add_during_deletion(fd):
                    nonlocal visits
                    if os.path.samestat(first_stat, os.fstat(fd)):
                        visits += 1
                        if visits == 3:
                            create(fresh)
                    return listdir(fd)

                with mock.patch.object(dsk.os, 'listdir', side_effect=add_during_deletion):
                    report = self.run_keeper(self.cfg(), lambda _: 10)
                self.assertTrue(os.path.lexists(fresh))
                self.assertEqual(report['deleted'], [])
                self.assertEqual(report['exit'], dsk.EXIT_ERROR)
                self.assertEqual([e['path'] for e in report['errors']], [old])

    def test_contents_target_mount_is_skipped(self):
        old = self.make('old', 100)
        with mock.patch.object(dsk.os.path, 'ismount', side_effect=lambda path: path == self.cache):
            report = self.run_keeper(self.cfg(), lambda _: 10)
        self.assertTrue(os.path.exists(old))
        self.assertEqual([e['path'] for e in report['skipped']], [self.cache])
        self.assertEqual(report['exit'], dsk.EXIT_OK)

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
