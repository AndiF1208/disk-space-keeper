#!/usr/bin/env python3
"""disk-space-keeper: free disk space on macOS automatically when it runs low.

Deletes only regenerable data from an explicit allowlist (Xcode DerivedData,
simulator and developer caches), oldest first, and only while free space is
below a threshold. Python 3.9+ standard library only.
"""
import argparse
import datetime
import errno
import fcntl
import json
import math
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
    if not isinstance(value, str) or not value.startswith(('/', '~')) or '\x00' in value:
        return False
    try:
        os.fsencode(value)
    except UnicodeEncodeError:
        return False
    return True


def valid_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    if isinstance(value, float) and not math.isfinite(value):
        return False
    return 0 <= value <= 10 ** 9


def load_config(path, required):
    """Return the validated config; built-in defaults if an optional file is absent."""
    try:
        with open(expand(path), encoding='utf-8') as fh:
            data = json.load(fh)
    except FileNotFoundError:
        if required:
            raise ConfigError('config file not found: ' + path)
        data = {}
    except (OSError, ValueError) as exc:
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
    for key in ('volume', 'lock_file', 'log_file'):
        if not valid_path(cfg.get(key)):
            raise ConfigError(key + ' must be a path starting with / or ~')
    if not isinstance(cfg.get('protected'), list) or not all(valid_path(p) for p in cfg['protected']):
        raise ConfigError('protected must be a list of paths starting with / or ~')
    if not isinstance(cfg.get('targets'), list):
        raise ConfigError('targets must be a list')
    for t in cfg['targets']:
        if not (isinstance(t, dict) and valid_path(t.get('path')) and t.get('mode') in ('contents', 'whole')
                and valid_number(t.get('min_age_hours'))):
            raise ConfigError('invalid target (need path, mode contents|whole, min_age_hours >= 0): %r' % (t,))
        for key in ('lock_file', 'log_file'):
            path = expand(cfg[key])
            if any(within(p, expand(t['path'])) for p in (path, os.path.realpath(path))):
                raise ConfigError('%s must not be inside target %s' % (key, t['path']))
    return cfg


def within(child, parent):
    """True if child is parent or below it, by path spelling or by filesystem identity.

    Identity (device and inode) also catches case-insensitive spellings and aliases.
    """
    if child == parent or child.startswith(parent.rstrip('/') + '/'):
        return True
    try:
        ref = os.stat(parent)
    except OSError:
        return False
    path = child
    while True:
        try:
            st = os.stat(path)
            if (st.st_dev, st.st_ino) == (ref.st_dev, ref.st_ino):
                return True
        except OSError:
            pass
        up = os.path.dirname(path)
        if up == path:
            return False
        path = up


def check_target(path, protected):
    """Return the target path or raise Refused. Only symlink-free paths are accepted."""
    if os.path.realpath(path) != path:
        raise Refused('target path contains a symlink')
    home = expand('~')
    if any(within(h, path) for h in (home, os.path.realpath(home))) or within('/System/Volumes/Data', path):
        raise Refused('target is the root, the home folder or one of its parents')
    for p in protected:
        entry = expand(p)
        for guarded in {entry, os.path.realpath(entry)}:  # the entry itself and its destination
            if within(path, guarded) or within(guarded, path):
                raise Refused('target overlaps protected path ' + entry)
    return path


DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def directory(path):
    fd = os.open('/', DIR_FLAGS)
    try:
        for part in path.split('/'):
            if part:
                child = os.open(part, DIR_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = child
        yield fd
    finally:
        os.close(fd)


def visit(parent, name, volume, delete=False, expected=None):
    """Measure or remove one entry relative to an open directory."""
    st = os.stat(name, dir_fd=parent, follow_symlinks=False)
    ident = st.st_dev, st.st_ino
    if expected is not None and ident != expected:
        raise OSError(errno.ESTALE, 'changed since it was checked', name)
    if st.st_dev != volume[0]:
        raise OSError(errno.EXDEV, 'mount boundary', name)
    size, newest = st.st_blocks * 512, st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        fd = os.open(name, DIR_FLAGS, dir_fd=parent)
        try:
            if not os.path.samestat(st, os.fstat(fd)):
                raise OSError(errno.ESTALE, 'directory changed', name)
            if os.fstatvfs(fd).f_fsid != volume[1]:
                raise OSError(errno.EXDEV, 'mount boundary', name)
            for child in os.listdir(fd):
                count, stamp, _ = visit(fd, child, volume, delete)
                size += count
                newest = max(newest, stamp)
        finally:
            os.close(fd)
        if delete:
            os.rmdir(name, dir_fd=parent)
    elif delete:
        os.unlink(name, dir_fd=parent)
    return size, newest, ident


def candidates(real, mode, min_age_hours, now):
    """(path, bytes, identity) eligible for deletion, oldest first."""
    base = os.path.dirname(real) if mode == 'whole' else real
    found = []
    with directory(base) as fd:
        volume = os.fstat(fd).st_dev, os.fstatvfs(fd).f_fsid
        names = [os.path.basename(real)] if mode == 'whole' else os.listdir(fd)
        for name in names:
            try:
                size, newest, ident = visit(fd, name, volume)
            except (OSError, RecursionError):
                continue
            if now - newest >= min_age_hours * 3600:
                found.append((newest, os.path.join(base, name), size, ident))
    return [(path, size, ident) for _, path, size, ident in sorted(found)]


def remove(path, ident, min_age_hours, now):
    """Measure the entry again and delete it; return False if it is too young by now."""
    with directory(os.path.dirname(path)) as fd:
        volume = os.fstat(fd).st_dev, os.fstatvfs(fd).f_fsid
        name = os.path.basename(path)
        if now - visit(fd, name, volume, expected=ident)[1] < min_age_hours * 3600:
            return False
        visit(fd, name, volume, delete=True, expected=ident)
    return True


def run(cfg, dry_run, free_fn=free_gb, now=None):
    """Clean up as configured and return the run report."""
    now = time.time() if now is None else now
    volume = expand(cfg['volume'])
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
            try:
                if not os.path.lexists(path):
                    continue
                real = check_target(path, cfg['protected'])
                items = candidates(real, target['mode'], target['min_age_hours'], now)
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
                if not dry_run:
                    try:
                        if not remove(item, ident, target['min_age_hours'], now):
                            continue
                    except (OSError, RecursionError) as exc:
                        report['errors'].append({'path': item, 'error': str(exc)})
                        continue
                planned += size
                report['deleted'].append({'path': item, 'bytes': size})
                print('%s %7.2f GB  %s' % ('would delete' if dry_run else 'deleted', size / GB, item))
    after = free_fn(volume)
    report['free_gb_after'] = round(after, 2)
    if report['errors']:
        report['exit'] = EXIT_ERROR
    elif after < cfg['emergency_gb']:
        report['exit'] = EXIT_EMERGENCY
    else:
        report['exit'] = EXIT_OK
    for err in report['errors']:
        print('error %s: %s' % (err['path'], err['error']), file=sys.stderr)
    print('%.1f GB free now' % after)
    return report


def open_private(path, flags):
    """Open a regular file without following a symlink at its last component."""
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    return os.open(path, flags | os.O_CREAT | os.O_NOFOLLOW, 0o600)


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
        lock_path, log_path = expand(cfg['lock_file']), expand(cfg['log_file'])
        lock_fd = open_private(lock_path, os.O_RDWR)  # never truncated
    except (ConfigError, OSError) as exc:
        print('error: %s' % exc, file=sys.stderr)
        return EXIT_ERROR
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('another run holds the lock: ' + lock_path, file=sys.stderr)
            return EXIT_LOCKED
        with os.fdopen(open_private(log_path, os.O_WRONLY | os.O_APPEND), 'a', encoding='utf-8') as log:
            report = run(cfg, args.dry_run, free_fn)
            log.write(json.dumps(report) + '\n')
        return report['exit']
    except OSError as exc:
        print('error: %s' % exc, file=sys.stderr)
        return EXIT_ERROR
    finally:
        os.close(lock_fd)


if __name__ == '__main__':
    sys.exit(main())
