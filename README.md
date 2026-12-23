# disk-space-keeper

[![CI](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml/badge.svg)](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml)

`disk-space-keeper` helps developers free disk space on macOS when Xcode, simulator, npm, pip and Homebrew caches fill up their Mac. It is a single Python script that you run on a schedule with launchd or cron. While free space is at or above a threshold you set, it cleans nothing. Below the threshold, it deletes regenerable data from an explicit allowlist, oldest first within each target, and stops once `target_gb` is free again.

```bash
git clone https://github.com/AndiF1208/disk-space-keeper.git && cd disk-space-keeper
```

## Features

- Acts only below a free-space threshold, and stops at a target.
- Deletes only allowlisted paths: whole folders, or the entries inside a folder that are older than a minimum age.
- Within each target, oldest entries go first. Age is measured by the newest file inside each entry, so recently modified caches are kept. Reading a file does not count.
- Refuses targets whose path contains a symlink, as well as `/`, your home folder and every path that overlaps a protected path.
- Never follows symlinks, crosses into other mounted volumes, or deletes entries it could not fully read.
- `--dry-run` shows what would be deleted and an estimate of the space that frees.
- A lock file prevents overlapping runs. Each completed run adds one JSON line to a log.
- Python 3.9+ standard library only. One file, MIT licensed.

## Install

From the cloned folder, copy the script to the path that the schedule examples use:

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

# Write your own config, then edit it
mkdir -p ~/.config/disk-space-keeper
python3 disk_space_keeper.py --print-default-config > ~/.config/disk-space-keeper/config.json

# Clean up for real
python3 disk_space_keeper.py
```

To preview the cleanup without a low disk, copy the config, set `threshold_gb` and `target_gb` above your current free space, and run it with `--dry-run --config <file>`.

## Configuration

The default config file is `~/.config/disk-space-keeper/config.json`; `--config <file>` uses another one. If no file exists, the built-in defaults from [`config.example.json`](config.example.json) apply. Keys you leave out fall back to these defaults. An unknown top-level key, or a path that does not start with `/` or `~`, is a config error.

| Key | Default | Meaning |
| --- | --- | --- |
| `volume` | `~` | Path whose volume is measured |
| `threshold_gb` | `25` | Start cleaning below this many free GB (decimal, as Finder shows them) |
| `target_gb` | `30` | Stop cleaning once this many GB are free |
| `emergency_gb` | `5` | Exit with code 3 if free space is still below this after a run without errors |
| `lock_file` | `~/.cache/disk-space-keeper/lock` | Prevents overlapping runs; must not be inside a target, not even through a symlink |
| `log_file` | `~/.cache/disk-space-keeper/log.jsonl` | One JSON line per completed run; same location rule as `lock_file` |
| `protected` | `~/Documents`, `~/Desktop`, `~/Pictures` | Never touched; overlapping targets are skipped |
| `targets` | see below | Processed in order |

Each target has three keys:

- `path`: the folder to clean. `~` is expanded.
- `mode`: `contents` deletes old entries inside the folder; `whole` deletes the folder itself.
- `min_age_hours`: only entries whose newest file is at least this old are deleted.

Keep all targets on the measured `volume`. Deleting on another volume does not raise the measured free space, so cleanup would not stop at `target_gb`.

The default targets are:

- Xcode DerivedData
- the Xcode cache
- CoreSimulator caches
- iOS DeviceSupport, for entries older than 30 days
- the pip, npm and Homebrew caches

## Run on a schedule

**launchd (recommended on macOS).** Copy [`launchd/com.example.disk-space-keeper.plist`](launchd/com.example.disk-space-keeper.plist) to `~/Library/LaunchAgents/`. Adjust the script path, then load it:

```bash
cp launchd/com.example.disk-space-keeper.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.disk-space-keeper.plist
```

It runs hourly at low I/O priority. Completed runs are recorded in the JSON log file. Runs that stop earlier, such as on a config error or a held lock, report only on stderr; to keep the console output, add `StandardOutPath` and `StandardErrorPath` pointing into a private folder.

**cron.**

```cron
0 * * * * /usr/bin/python3 /usr/local/bin/disk_space_keeper.py >/dev/null 2>&1
```

## Safety model

- Only paths listed under `targets` are ever deleted.
- The tool refuses a target whose path contains a symlink, or that is `/`, your home folder or one of its parents. If the home folder is itself a symlink, its real location and the parents of that are refused too. It also refuses a target that contains, or sits inside, a `protected` path or the destination of a symlinked protected path. Paths are compared both by spelling and by filesystem identity, so case variants and aliases are caught.
- Symlinks inside a target are removed as links. Their destinations are never touched.
- An entry is skipped if any part of it is unreadable or on another mounted volume. Entries skipped as unreadable, including a `whole` target, are not reported. Right before deletion, the tool measures the entry again and keeps it if it is no longer the same file or if its newest file is now younger than `min_age_hours`.
- Deletion starts only below `threshold_gb` and stops at `target_gb`. `--dry-run` deletes nothing.
- The log file is opened before anything is deleted; if that fails, the run deletes nothing. A completed run logs each fully deleted entry with its path and estimated size, which can be too high when files share storage. A failed deletion is logged as an error and may have removed part of the entry. An interrupted run may leave no log line.

Everything in the default allowlist can be regenerated. The next build or install recreates it, which can take time.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | OK |
| 2 | Invalid command line option |
| 3 | Free space is still below `emergency_gb` after cleanup |
| 4 | Another run holds the lock |
| 5 | Config error, log file that cannot be opened, unreadable `contents` target or failed deletion; takes precedence over 3 |

Dry runs use the same codes. Error details are on stderr; those of a completed run are also in the log.

## FAQ

### How do I free up disk space on a Mac for Xcode?

Delete Xcode DerivedData, old iOS DeviceSupport folders and simulator caches. `disk-space-keeper` does this automatically when space runs low. Below the threshold, `python3 disk_space_keeper.py --dry-run` estimates how much it would free; [Quick start](#quick-start) shows how to preview it earlier.

### How can cleanup start automatically when disk space runs low?

Schedule the script with launchd or cron, as shown in [Run on a schedule](#run-on-a-schedule). Each run checks free space and cleans only below `threshold_gb`, so with the hourly examples cleanup starts within about an hour while the Mac is awake.

### Can I safely delete the DerivedData folder?

Yes. DerivedData holds build products, indexes and logs, which Xcode rebuilds on the next build, so that build is slower. By default the tool only deletes DerivedData entries not modified for 24 hours.

### How do I remove unavailable iOS simulators?

Run `xcrun simctl delete unavailable`. It removes simulators that the current Xcode SDK does not support. `disk-space-keeper` does not run it for you, because it deletes simulator data outside the allowlist; it only cleans the simulator cache folder.

### Can I remove old iOS DeviceSupport versions?

Yes. Xcode recreates an entry the next time you connect a device with that iOS version. By default only entries older than 30 days are removed.

### Will it delete my documents or projects?

No. It only deletes paths listed in `targets`. Your home folder, `/`, symlinked targets and `protected` paths are refused.

### How do I clear the npm, pip and Homebrew caches?

`disk-space-keeper` clears them when space runs low: `~/.npm/_cacache`, `~/Library/Caches/pip` and `~/Library/Caches/Homebrew` are default targets. You can add any other regenerable cache folder to `targets`.

### Does it need root or Full Disk Access?

No. It runs as your user and cleans folders in your home directory.

## Development

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
