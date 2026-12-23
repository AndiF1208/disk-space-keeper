#!/usr/bin/env python3
"""disk-space-keeper: free disk space on macOS automatically when it runs low.

Deletes allowlisted caches (by default Xcode, simulator and developer caches).
Once free space is below a threshold, it cleans up, oldest first within each
target, until a target amount is free. Python 3.9+ standard library only.
"""
import argparse
import datetime
import errno
import fcntl
import json
import os
import shutil
import stat
import sys
import time
from contextlib import contextmanager

__version__ = '1.0.0'

GB = 1000 ** 3  # decimal gigabytes, as shown by Finder
DEFAULT_CONFIG_PATH = '~/.config/disk-space-keeper/config.json'
DEFAULT_CONFIG = {
    'volume': '~',
    'threshold_gb': 25,
    'target_gb': 30,
    'emergency_gb': 5,
    'lock_file': '~/.cache/disk-space-keeper/lock',
    'log_file': '~/.cache/disk-space-keeper/log.jsonl',
    'protected': ['~/Documents', '~/Desktop', '~/Pictures'],
    'targets': [
        {'path': '~/Library/Developer/Xcode/DerivedData', 'mode': 'contents', 'min_age_hours': 24},
        {'path': '~/Library/Caches/com.apple.dt.Xcode', 'mode': 'whole', 'min_age_hours': 24},
        {'path': '~/Library/Developer/CoreSimulator/Caches', 'mode': 'contents', 'min_age_hours': 24},
        {'path': '~/Library/Developer/Xcode/iOS DeviceSupport', 'mode': 'contents', 'min_age_hours': 720},
        {'path': '~/Library/Caches/pip', 'mode': 'whole', 'min_age_hours': 24},
        {'path': '~/.npm/_cacache', 'mode': 'whole', 'min_age_hours': 24},
        {'path': '~/Library/Caches/Homebrew', 'mode': 'contents', 'min_age_hours': 24},
    ],
}
EXIT_OK, EXIT_EMERGENCY, EXIT_LOCKED, EXIT_ERROR = 0, 3, 4, 5


class ConfigError(Exception):
    pass


class Refused(Exception):
    pass


def expand(path):
    return os.path.abspath(os.path.expanduser(path))


def free_gb(path):
    return shutil.disk_usage(path).free / GB


def valid_path(value):
    if not isinstance(value, str) or '\x00' in value:
        return False
    try:
        value = os.path.expanduser(value)
        os.fsencode(value)
    except UnicodeEncodeError:
        return False
    return os.path.isabs(value) and '..' not in value.split('/')


def valid_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10 ** 9


def load_config(path, required):
    """Return the validated config; built-in defaults if an optional file is absent."""
    try:
        with open(expand(path), encoding='utf-8') as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if required:
            raise ConfigError('config file not found: ' + path)
        data = {}
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError('cannot read config %s: %s' % (path, exc))
    if not isinstance(data, dict):
        raise ConfigError('config must be a JSON object')
    unknown = sorted(set(data) - set(DEFAULT_CONFIG))
    if unknown:
        raise ConfigError('unknown config key: ' + ', '.join(unknown))
    cfg = {**DEFAULT_CONFIG, **data}
    numbers = [cfg.get(k) for k in ('emergency_gb', 'threshold_gb', 'target_gb')]
    if not all(valid_number(n) for n in numbers):
        raise ConfigError('emergency_gb, threshold_gb and target_gb must be finite numbers >= 0')
    if not numbers[0] <= numbers[1] <= numbers[2]:
        raise ConfigError('require emergency_gb <= threshold_gb <= target_gb')
    if not isinstance(cfg.get('protected'), list) or not all(valid_path(p) for p in cfg['protected']):
        raise ConfigError('protected must be a list of paths starting with / or ~')
    if not isinstance(cfg.get('targets'), list):
        raise ConfigError('targets must be a list')
    for t in cfg['targets']:
        if not (isinstance(t, dict) and valid_path(t.get('path')) and t.get('mode') in ('contents', 'whole')
                and valid_number(t.get('min_age_hours'))):
            raise ConfigError('invalid target (need path, mode contents|whole, min_age_hours >= 0): %r' % (t,))
    for key in ('volume', 'lock_file', 'log_file'):
        if not valid_path(cfg.get(key)):
            raise ConfigError(key + ' must be a path starting with / or ~')
        value = expand(cfg[key])
        cfg[key] = value = (os.path.realpath(value) if key == 'volume' else
                            os.path.join(os.path.realpath(os.path.dirname(value)), os.path.basename(value)))
        for t in cfg['targets']:
            if within(value, expand(t['path'])):
                raise ConfigError('%s must not be inside target %s' % (key, t['path']))
        if key != 'volume' and any(within(value, expand(p)) for p in [path, *cfg['protected']]):
            raise ConfigError(key + ' must not overlap a protected path or the config file')
    return cfg


def within(child, parent):
    """True if child is parent or below it, by path spelling or by filesystem identity.

    Identity (device and inode) also catches case-insensitive spellings and aliases.
    """
    parents = (parent, os.path.realpath(parent))
    for path in (child, os.path.realpath(child)):
        if any(path == p or path.startswith(p.rstrip('/') + '/') for p in parents):
            return True
        while path:
            if os.path.exists(parent) and os.path.exists(path) and os.path.samefile(path, parent):
                return True
            path = os.path.dirname(path.rstrip('/'))
    return False


def check_target(path, protected):
    if os.path.realpath(path) != path:
        raise Refused('target path contains a symlink')
    if within(expand('~'), path) or within('/System/Volumes/Data', path):
        raise Refused('target is the root, the home folder or one of its parents')
    for entry in map(expand, protected):
        if within(path, entry) or within(entry, path):
            raise Refused('target overlaps protected path ' + entry)


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def directory(path):
    fd = os.open('/', DIR_FLAGS)
    try:
        for part in filter(None, path.split('/')):
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def visit(parent, name, volume, cutoff=None, expected=None):
    """Measure or remove one entry relative to an open directory."""
    st = os.stat(name, dir_fd=parent, follow_symlinks=False)
    ident = st.st_dev, st.st_ino
    if expected is not None and ident != expected:
        raise OSError(errno.ESTALE, 'changed since it was checked', name)
    if st.st_dev != volume[0]:
        raise OSError(errno.EXDEV, 'mount boundary', name)
    if cutoff is not None and st.st_mtime > cutoff:
        raise OSError(errno.ESTALE, 'modified within the minimum age', name)
    size, newest = st.st_blocks * 512, st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
        try:
            if not os.path.samestat(st, os.fstat(fd)):
                raise OSError(errno.ESTALE, 'directory changed', name)
            if os.fstatvfs(fd).f_fsid != volume[1]:
                raise OSError(errno.EXDEV, 'mount boundary', name)
            for child in os.listdir(fd):
                count, stamp, _ = visit(fd, child, volume, cutoff)
                size += count
                newest = max(newest, stamp)
        finally:
            os.close(fd)
    if cutoff is not None:
        (os.rmdir if stat.S_ISDIR(st.st_mode) else os.unlink)(name, dir_fd=parent)
    return size, newest, ident


def candidates(real, mode, cutoff):
    """(path, bytes, identity) eligible for deletion, oldest first."""
    base = os.path.dirname(real) if mode == 'whole' else real
    found = []
    with directory(base) as fd:
        volume = os.fstat(fd).st_dev, os.fstatvfs(fd).f_fsid
        if mode == 'contents' and volume[0] != os.stat('..', dir_fd=fd).st_dev:
            raise Refused('target is a mount point')
        names = [os.path.basename(real)] if mode == 'whole' else os.listdir(fd)
        for name in names:
            try:
                size, newest, ident = visit(fd, name, volume)
            except (OSError, RecursionError):
                continue
            if newest <= cutoff:
                found.append((newest, os.path.join(base, name), size, ident))
    return [(path, size, ident) for _, path, size, ident in sorted(found)]


def remove(path, ident, cutoff):
    """Measure the entry again and delete it; return False if it is too young by now."""
    with directory(os.path.dirname(path)) as fd:
        volume = os.fstat(fd).st_dev, os.fstatvfs(fd).f_fsid
        name = os.path.basename(path)
        if visit(fd, name, volume, expected=ident)[1] > cutoff:
            return False
        hidden = '.disk-space-keeper-' + os.urandom(16).hex()
        os.rename(name, hidden, src_dir_fd=fd, dst_dir_fd=fd)
        try:
            visit(fd, hidden, volume, cutoff, expected=ident)
        except (OSError, RecursionError) as exc:
            raise OSError(errno.EIO, str(exc), os.path.join(os.path.dirname(path), hidden)) from exc
    return True


def run(cfg, dry_run, free_fn=free_gb, now=None):
    """Clean up as configured and return the run report."""
    now = time.time() if now is None else now
    volume = cfg['volume']
    before = free_fn(volume)
    report = {'time': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
              'dry_run': dry_run, 'free_gb_before': round(before, 2),
              'deleted': [], 'skipped': [], 'errors': []}
    if before >= cfg['threshold_gb']:
        print('%.1f GB free >= threshold %s GB: nothing to do' % (before, cfg['threshold_gb']))
    else:
        print('%.1f GB free < threshold %s GB: cleaning up to %s GB'
              % (before, cfg['threshold_gb'], cfg['target_gb']))
        planned = 0

        def done():
            free = before + planned / GB if dry_run else free_fn(volume)
            return free >= cfg['target_gb']

        for target in cfg['targets']:
            if done():
                break
            path = expand(target['path'])
            cutoff = now - target['min_age_hours'] * 3600
            try:
                os.lstat(path)
                check_target(path, cfg['protected'])
                items = candidates(path, target['mode'], cutoff)
            except FileNotFoundError:
                continue
            except Refused as exc:
                report['skipped'].append({'path': path, 'reason': str(exc)})
                print('skip %s: %s' % (path, exc))
                continue
            except OSError as exc:
                report['errors'].append({'path': path, 'error': str(exc)})
                continue
            for item, size, ident in items:
                if done():
                    break
                try:
                    if not dry_run and not remove(item, ident, cutoff):
                        continue
                except (OSError, RecursionError) as exc:
                    report['errors'].append({'path': item, 'error': str(exc)})
                    continue
                planned += size
                report['deleted'].append({'path': item, 'bytes': size})
                print('%s %7.2f GB  %s' % ('would delete' if dry_run else 'deleted', size / GB, item))
    after = free_fn(volume)
    report['free_gb_after'] = round(after, 2)
    report['exit'] = EXIT_EMERGENCY if after < cfg['emergency_gb'] else EXIT_OK
    if report['errors']:
        report['exit'] = EXIT_ERROR
    for err in report['errors']:
        print('error %s: %s' % (err['path'], err['error']), file=sys.stderr)
    print('%.1f GB free now' % after)
    return report


def open_private(path, flags):
    with directory(os.path.dirname(path)) as parent:
        fd = os.open(os.path.basename(path), flags | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                     dir_fd=parent)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OSError(errno.EINVAL, 'not a regular file with exactly one hard link', path)
    return fd


def main(argv=None, free_fn=free_gb):
    parser = argparse.ArgumentParser(
        prog='disk_space_keeper.py',
        description='Free disk space on macOS by deleting allowlisted developer caches '
                    'when free space drops below a threshold.')
    parser.add_argument('--config', help='JSON config file (default: %s)' % DEFAULT_CONFIG_PATH)
    parser.add_argument('--dry-run', action='store_true', help='show what would be deleted, delete nothing')
    parser.add_argument('--print-default-config', action='store_true', help='print the built-in config and exit')
    parser.add_argument('--version', action='version', version='%(prog)s ' + __version__)
    args = parser.parse_args(argv)
    if args.print_default_config:
        print(json.dumps(DEFAULT_CONFIG, indent=2))
        return EXIT_OK
    try:
        cfg = load_config(args.config or DEFAULT_CONFIG_PATH, required=bool(args.config))
        for key in ('lock_file', 'log_file'):
            os.makedirs(os.path.dirname(cfg[key]), mode=0o700, exist_ok=True)
        with os.fdopen(open_private(cfg['lock_file'], os.O_RDWR), 'rb') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('another run holds the lock: ' + cfg['lock_file'], file=sys.stderr)
                return EXIT_LOCKED
            os.close(open_private(cfg['log_file'], os.O_WRONLY | os.O_APPEND))
            volume = cfg['volume']
            with directory(os.path.dirname(volume) if os.path.isfile(volume) else volume) as fd:
                report = run(cfg, args.dry_run, lambda _: free_fn(fd))
            with os.fdopen(open_private(cfg['log_file'], os.O_WRONLY | os.O_APPEND), 'a', encoding='utf-8') as log:
                log.write(json.dumps(report) + '\n')
        return report['exit']
    except (ConfigError, OSError, RecursionError) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return EXIT_ERROR


if __name__ == '__main__':
    sys.exit(main())
