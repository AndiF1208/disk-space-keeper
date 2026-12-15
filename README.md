# disk-space-keeper

[![CI](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml/badge.svg)](https://github.com/AndiF1208/disk-space-keeper/actions/workflows/ci.yml)

Automatically free disk space on macOS by cleaning Xcode DerivedData, simulator and developer caches whenever free space drops below a threshold.

`disk-space-keeper` is a single Python script with no dependencies. Run it on a schedule with launchd or cron. While your disk has enough free space, it does nothing. When free space falls below `threshold_gb`, it deletes regenerable data from an explicit allowlist, oldest first. It stops as soon as `target_gb` is free again.

## Why

Xcode, the iOS Simulator, npm, pip and Homebrew all fill your disk with caches that can be rebuilt. A full disk breaks builds, simulators and Time Machine at the worst moment. Most cleanup tools either need a click or delete too much. This tool runs unattended and deletes only paths you list. Nothing is cleaned while free space is above the threshold.

## Features

- Acts only below a free-space threshold, and stops at a target.
- Deletes only allowlisted paths: whole folders, or the entries inside a folder that are older than a minimum age.
- Within each target, oldest entries go first. Age is measured by the newest file inside each entry, so caches still in use are kept.
- Refuses targets whose path contains a symlink, as well as `/`, your home folder and every path that overlaps a protected path.
- Never follows symlinks, crosses into other mounted volumes, or deletes entries it could not fully read.
- `--dry-run` shows what would be deleted and how much space that frees.
- A lock file prevents overlapping runs. Each run adds one JSON line to a log.
- Python 3.9+ standard library only. One file, MIT licensed.

## Install

```bash
git clone https://github.com/AndiF1208/disk-space-keeper.git
cd disk-space-keeper
sudo install -m 755 disk_space_keeper.py /usr/local/bin/disk_space_keeper.py
```

You can also download just the script:

```bash
curl -fsSLo disk_space_keeper.py https://raw.githubusercontent.com/AndiF1208/disk-space-keeper/main/disk_space_keeper.py
```

macOS ships `/usr/bin/python3` with the Xcode Command Line Tools.

## Quick start

```bash
# See what would happen, without deleting anything
python3 disk_space_keeper.py --dry-run

# Write your own config, then edit it
mkdir -p ~/.config/disk-space-keeper
python3 disk_space_keeper.py --print-default-config > ~/.config/disk-space-keeper/config.json

# Clean up for real
python3 disk_space_keeper.py
```

To try the cleanup without a low disk, copy the config, set `threshold_gb` and `target_gb` above your current free space, and run it with `--dry-run --config <file>`.

## Configuration

The default config file is `~/.config/disk-space-keeper/config.json`; `--config <file>` uses another one. If no file exists, the built-in defaults from [`config.example.json`](config.example.json) apply. Keys you leave out fall back to these defaults.

| Key | Default | Meaning |
| --- | --- | --- |
| `volume` | `~` | Path whose volume is measured |
| `threshold_gb` | `25` | Start cleaning below this many free GB (decimal, as Finder shows them) |
| `target_gb` | `30` | Stop cleaning once this many GB are free |
| `emergency_gb` | `5` | Exit with code 3 if free space is still below this after the run |
| `lock_file` | `~/.cache/disk-space-keeper/lock` | Prevents overlapping runs; must not be inside a target |
| `log_file` | `~/.cache/disk-space-keeper/log.jsonl` | One JSON line per run; must not be inside a target |
| `protected` | `~/Documents`, `~/Desktop`, `~/Pictures` | Never touched; overlapping targets are skipped |
| `targets` | see below | Processed in order |

Each target has three keys:

- `path`: the folder to clean. `~` is expanded.
- `mode`: `contents` deletes old entries inside the folder; `whole` deletes the folder itself.
- `min_age_hours`: only entries whose newest file is at least this old are deleted.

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

It runs hourly at low I/O priority. The run log is the JSON log file; add `StandardOutPath` and `StandardErrorPath` pointing into a private folder if you also want the console output.

**cron.**

```cron
0 * * * * /usr/bin/python3 /usr/local/bin/disk_space_keeper.py >/dev/null 2>&1
```

## Safety model

- Only paths listed under `targets` are ever deleted.
- The tool refuses a target whose path contains a symlink, or that is `/`, your home folder or one of its parents. It also refuses a target that contains, or sits inside, a `protected` path or the destination of a symlinked protected path. Paths are compared both by spelling and by filesystem identity, so case variants and aliases are caught.
- Symlinks inside a target are removed as links. Their destinations are never touched.
- An entry is skipped if any part of it is unreadable or on another mounted volume. Right before deletion, the tool re-checks that the entry is the same file it measured.
- Deletion starts only below `threshold_gb` and stops at `target_gb`. `--dry-run` deletes nothing.
- Every deletion is recorded in the log with its path and size.

Everything in the default allowlist can be regenerated. The next build or install recreates it, which can take time.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | OK, including dry runs |
| 3 | Free space is still below `emergency_gb` after cleanup |
| 4 | Another run holds the lock |
| 5 | Config error, unreadable target or failed deletion (details on stderr and in the log) |

## FAQ

### How do I free up disk space on a Mac for Xcode?

Delete Xcode DerivedData, old iOS DeviceSupport folders and simulator caches. `disk-space-keeper` does this automatically when space runs low. Run `python3 disk_space_keeper.py --dry-run` to see how much it would free.

### Is it safe to delete Xcode DerivedData?

Yes. DerivedData holds build products, indexes and logs. Xcode rebuilds them on the next build, which makes that build slower. By default the tool only deletes DerivedData entries untouched for 24 hours.

### How do I delete unavailable iOS simulators?

Run `xcrun simctl delete unavailable`. It removes simulators whose runtime is no longer installed. `disk-space-keeper` does not run it for you, because it deletes simulator data outside the allowlist; it only cleans the simulator cache folder.

### Can I delete the iOS DeviceSupport folder?

Yes. Xcode recreates an entry the next time you connect a device with that iOS version. By default only entries older than 30 days are removed.

### Will it delete my documents or projects?

No. It only deletes paths listed in `targets`. Your home folder, `/`, symlinked targets and `protected` paths are refused.

### How do I clean the npm, pip or Homebrew cache automatically?

These caches are in the default targets: `~/.npm/_cacache`, `~/Library/Caches/pip` and `~/Library/Caches/Homebrew`. You can add any other regenerable cache folder to `targets`.

### Does it need root or Full Disk Access?

No. It runs as your user and cleans folders in your home directory.

## Development

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
