# Simple Podcast Sync for Aftershokz XTRAINERZ

Plug in your XTRAINERZ, see your Apple Podcasts library side-by-side with
what's already on the device, queue new episodes, mark old ones for deletion,
set the playback order, then sync and eject — all from one TUI.

## Features

- 🔌 **Waits for the device** — start the app any time; it proceeds automatically
  when the XTRAINERZ mounts (or install the optional auto-launch agent so
  plugging in the device opens the app for you)
- 📚 **Library vs device view** — recent Apple Podcasts downloads on the left,
  device contents on the right; episodes already on the device are marked
- ➕ **Queue / unqueue** new episodes with a single keypress
- 🗑️ **Mark old files for deletion** (default is keep — nothing is deleted
  unless you say so)
- 🔀 **Reorder playback** — files are written to the device in your chosen
  order (FAT directory order) and prefixed `01_`, `02_`, … so the order sticks
- ⏩ **Optional 2x speed** — episodes are converted with ffmpeg (pitch
  preserved); toggle with `x` or disable with `--no-speedup`
- 📊 **Live sync progress** with a log, then **optional eject**

## Requirements

- macOS
- Python 3.9+
- `pip install -r requirements.txt` (Textual + Rich)
- `ffmpeg` on your PATH if you use 2x speed (`brew install ffmpeg`)
- Apple Podcasts app with downloaded episodes
- XTRAINERZ that mounts as `/Volumes/XTRAINERZ`

## Usage

```bash
python3 podcast_sync.py
```

Plug in the device before or after starting — the app waits for it.

### Keys

| Key | Where | Action |
| --- | --- | --- |
| `↑` / `↓` | either pane | move the highlight |
| `space` / `enter` | library pane | queue / unqueue an episode |
| `space` / `enter` | device pane | toggle delete (existing) or unqueue (new) |
| `[` / `]` (or `ctrl+↑`/`ctrl+↓`) | device pane | move item up / down the play order |
| `tab` | anywhere | switch pane |
| `x` | anywhere | toggle 2x speed conversion |
| `s` | anywhere | sync |
| `r` | anywhere | rescan library + device |
| `q` | anywhere | quit |

After a sync you're offered **Eject device** / **Keep mounted** / **Back**.

### Options

```
--device PATH   device mount point (default /Volumes/XTRAINERZ)
--db PATH       Apple Podcasts MTLibrary.sqlite (default: auto-detect)
--limit N       how many recent episodes to list (default 25)
--no-speedup    copy audio as-is instead of converting to 2x
```

`PODCAST_SYNC_DEVICE` and `PODCAST_SYNC_DB` environment variables work too.

## Auto-open when you plug in the device

```bash
./autolaunch/install.sh
```

This installs a per-user LaunchAgent that opens the sync app in a Terminal
window whenever the XTRAINERZ mounts. Remove it with
`./autolaunch/install.sh --uninstall`.

## How the sync works

1. Files you marked are deleted from the device.
2. New episodes are (optionally) converted to 2x speed and copied into a
   staging folder on the device.
3. Everything that remains is re-written into `Podcasts/` in your chosen
   order — same-volume renames, so it's fast. Files get `NN_` name prefixes,
   and because each directory entry is recreated in sequence, players that use
   FAT order (like the XTRAINERZ) also play in that order. Audio files found
   elsewhere on the device are consolidated into `Podcasts/`.
4. Writes are flushed, then you can eject.

Interrupted syncs are safe to re-run: leftover staging folders are cleaned up
on the next sync.

## Development / troubleshooting

- `python3 test_podcast_sync.py` — unit tests (run anywhere, no device needed)
- `python3 test_podcasts.py` — diagnostic that checks Apple Podcasts database
  access
- `podcast_sync.log` — written next to the app on each run
- You can point the app at a fake device folder and database for testing:
  `python3 podcast_sync.py --device /tmp/fake-device --db /tmp/fake.sqlite`
