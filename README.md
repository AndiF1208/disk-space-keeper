# disk-space-keeper

[![CI](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml/badge.svg)](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml)

`disk-space-keeper` helps developers free disk space on macOS when Xcode, simulator, npm, pip and Homebrew caches fill up their Mac. It is a single Python script that you run on a schedule with launchd or cron. While free space is at or above `threshold_gb`, it cleans nothing. Below that, it cleans until `target_gb` is reached or no eligible entries remain.

```bash
git clone https://github.com/AndiF1208/disk-space-keeper.git && cd disk-space-keeper
```

## Features

- Cleans allowlisted paths in order, either as a whole or by deleting entries inside a folder.
- Within each target, oldest entries go first. Age uses the newest modification time of the entry or any file, link or folder inside it. Reading a file does not count.
- Refuses targets whose path contains a symlink, as well as `/`, your home folder and every path that overlaps a protected path.
- Never follows symlinks or enters other mounted volumes inside a target.
- `--dry-run` deletes nothing. It shows what would be deleted and an estimate of the space that frees.
- A lock file prevents overlapping runs. Each completed run adds one JSON line to a log.
- Python 3.9+ standard library only. One file, MIT licensed.

## Install

From a local checkout, copy the script to the path used by the schedule examples.

```bash
sudo mkdir -p /usr/local/bin
sudo install -m 755 disk_space_keeper.py /usr/local/bin/disk_space_keeper.py
```

You can also download just the script:

```bash
curl -fsSLo disk_space_keeper.py https://raw.githubusercontent.com/AndiF1208/disk-space-keeper/main/disk_space_keeper.py
```

macOS ships `/usr/bin/python3` with the Xcode Command Line Tools.

## Quick start

```bash
# Preview without deleting; lists entries only when free space is below threshold_gb
python3 disk_space_keeper.py --dry-run

# Create a config if none exists, then edit it
mkdir -p ~/.config/disk-space-keeper
test -e ~/.config/disk-space-keeper/config.json || python3 disk_space_keeper.py --print-default-config > ~/.config/disk-space-keeper/config.json

# Clean up for real
python3 disk_space_keeper.py
```

To preview cleanup with more free space, copy the config and set `threshold_gb` above the current free space. Set `target_gb` at least as high as `threshold_gb`. Run with `--dry-run --config <file>`.

## Configuration

Without `--config`, the script uses the built-in defaults shown in [`config.example.json`](config.example.json) if `~/.config/disk-space-keeper/config.json` is missing. Omitted keys also use these defaults. A missing file passed to `--config`, an unknown top-level key or JSON nested too deeply is a config error (exit 5). `~` is expanded in paths. Paths inside the config must then be absolute and contain no `..` component, or the run exits with code 5.

| Key | Default | Meaning |
| --- | --- | --- |
| `volume` | `~` | Path whose volume is measured. Must exist. This folder (or its parent for a file), the folders of `lock_file` and `log_file`, and all folders above them must be readable. Otherwise, the run exits with code 5 and deletes nothing. |
| `threshold_gb` | `25` | Start cleaning below this many free GB (decimal, as Finder shows them) |
| `target_gb` | `30` | Stop cleaning once this many GB are free |
| `emergency_gb` | `5` | Exit with code 3 if free space is still below this after a run without errors |
| `lock_file` | `~/.cache/disk-space-keeper/lock` | Prevents overlapping runs |
| `log_file` | `~/.cache/disk-space-keeper/log.jsonl` | One JSON line per completed run |
| `protected` | `~/Documents`, `~/Desktop`, `~/Pictures` | Overlapping targets are skipped |
| `targets` | see below | Processed in order |

`lock_file` and `log_file` must be regular files with exactly one hard link, outside all targets and protected paths. Neither may be a symlink or refer to the active config file. If these initial checks fail, the run exits with code 5 before deleting anything or writing to either file. Symlinks in `volume` and in these files' parent folders are resolved once at the start. Volume, lock and log files are opened without following symlinks below the resolved paths. The volume is opened once for all measurements, so later path changes have no effect. The log file is opened and checked before deletion begins. It is opened and checked again immediately before the log line is written. The line goes to the file at the resolved `log_file` path at that moment. If that file is a symlink, is reached through one or has more than one hard link, nothing is written. The reason goes to stderr and the run exits with code 5, including in a dry run. A change after this last check can still affect the write.

Each target has three keys.

- `path` gives the path to clean.
- `mode` selects what to delete. `contents` deletes eligible entries inside a folder. `whole` deletes the path itself, whether it is a folder or a single file.
- `min_age_hours` sets how old an entry's newest modification must be.

Keep targets on the measured `volume`. Deleting on another volume does not raise the measured free space, so cleanup would not stop at `target_gb`. A `volume` path inside a target is a config error.

The default targets are listed below.

- Xcode DerivedData
- the Xcode cache
- CoreSimulator caches
- iOS DeviceSupport, for entries older than 30 days
- the pip, npm and Homebrew caches

## Run on a schedule

**launchd (recommended on macOS).** Copy [`launchd/com.example.disk-space-keeper.plist`](launchd/com.example.disk-space-keeper.plist) to `~/Library/LaunchAgents/`. Adjust the script path, then load it:

```bash
mkdir -p ~/Library/LaunchAgents
cp launchd/com.example.disk-space-keeper.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.disk-space-keeper.plist
```

It runs hourly at low I/O priority. Completed runs are recorded in the JSON log file. Runs that stop earlier, such as on a config error or a held lock, report only on stderr; to keep the console output, add `StandardOutPath` and `StandardErrorPath` pointing into a private folder.

**cron.**

```cron
0 * * * * /usr/bin/python3 /usr/local/bin/disk_space_keeper.py >/dev/null 2>&1
```

## Safety model

- Deletion starts from entries reached through the paths listed under `targets`. Concurrent moves can take an open folder outside those paths while deletion continues.
- The tool refuses a target whose path contains a symlink, or that is `/`, your home folder or one of its parents. If the home folder is itself a symlink, its real location and the parents of that are refused too. It also refuses a target that contains, or sits inside, a `protected` path or the destination of a symlinked protected path. Paths are compared both by spelling and by filesystem identity, so case variants and aliases are caught. A root alias such as `/.vol/<device>/2` is refused as a target and, as a protected path, covers everything below `/`.
- The tool removes symlinks inside a target without following them.
- The tool skips unreadable folders and any entry that contains one. It also skips entries that cross a mount boundary. Entries skipped this way, including a `whole` target, are not reported. An old unreadable file can still be deleted from a writable folder.
- A `contents` target that is itself a mount point is refused and listed as skipped. This check uses the opened directory, so a filesystem mounted there before it opens is refused too. Missing targets are skipped silently. If a target cannot be examined, for example because its parent is not searchable, the run exits with code 5.
- The tool checks age under the original name, then renames eligible entries to an unpredictable hidden name in the same folder through the open directory descriptor. It deletes them there with identity and age checks. If a check before the rename or the rename itself fails, the entry keeps its original name and none of it is deleted. Only errors after the rename leave a hidden remainder and report its full hidden path. Errors cause exit code 5. After an interruption, only the folder itself may show the remainder. POSIX has no call to delete by an open descriptor, so these checks cannot prevent every race. An entry replaced between the last check and the rename stays under the hidden name and is not deleted in that run. Programs with a folder inside the entry already open, or that find the hidden name, can still move or replace things during deletion. A file placed there between its last check and deletion can be deleted even if it is too young. Do not run cleanup while other programs need that data.
- The log file must open before deletion begins. The log lists deleted entries. For a dry run it lists what would be deleted. Size estimates can be too high when files share storage. A failed deletion is logged as an error and may have removed part of the entry. If any free-space measurement fails, the run stops with exit code 5 and an error on stderr. No log line is written, including for entries deleted before the failure. An interrupted run may leave no log line. A hidden remainder in a `contents` target is an ordinary entry subject to the same cleanup rules. For a `whole` target, it remains beside the original path and is not cleaned by that target on later runs.

Most default data can be regenerated. Xcode rebuilds DerivedData build products and indexes. Logs from earlier builds are lost when their entries are deleted. Xcode recreates DeviceSupport when you connect a device with that iOS version.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | OK |
| 2 | Invalid command line option |
| 3 | Free space is still below `emergency_gb` after cleanup |
| 4 | Another run holds the lock |
| 5 | Config error, unusable lock or log file, target that cannot be examined, failed free-space measurement, or failed deletion. Takes precedence over 3. |

Dry runs use the same codes. Error details are on stderr; those of a completed run are also in the log.

## FAQ

### How do I free up disk space on a Mac for Xcode?

The default targets include Xcode DerivedData, iOS DeviceSupport and simulator caches. The script cleans eligible entries when free space is low. [Quick start](#quick-start) shows how to preview cleanup.

### How can cleanup start automatically when disk space runs low?

Use the hourly launchd or cron examples. A run starts cleaning if free space is below `threshold_gb`. See [Run on a schedule](#run-on-a-schedule).

### Can I safely delete the DerivedData folder?

Yes, but the logs of earlier builds are lost. Xcode rebuilds build products and indexes. By default, the tool removes only entries whose newest modification is at least 24 hours old.

### How do I remove unavailable iOS simulators?

Run `xcrun simctl delete unavailable`. It removes simulators that the current Xcode SDK does not support. `disk-space-keeper` does not run it for you, because it deletes simulator data outside the allowlist; it only cleans the simulator cache folder.

### Can I remove old iOS DeviceSupport versions?

Yes. Xcode recreates an entry the next time you connect a device with that iOS version. By default only entries older than 30 days are removed.

### Will it delete my documents or projects?

Not with the default targets. They cover developer caches and support files. Custom targets can include documents or projects. List any paths you need to keep in `protected`.

### How do I clear the npm, pip and Homebrew caches?

When low space triggers cleanup, the script applies a 24-hour age rule to these caches. It deletes the npm and pip caches (`~/.npm/_cacache` and `~/Library/Caches/pip`) only as whole caches. Each cache and everything in it must be at least 24 hours past its last modification. The rule applies to each entry inside `~/Library/Caches/Homebrew`.

### Does it need root or Full Disk Access?

It does not need root. It runs as your user, and the default targets are in your home directory. The script does not check for Full Disk Access.

## Development

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
