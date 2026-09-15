#!/usr/bin/env python3
"""
Simple Podcast Sync for Aftershokz XTRAINERZ

Plug in the device, see your Apple Podcasts library next to what's already on
the device, queue new episodes, mark old ones for deletion, reorder playback,
then sync and (optionally) eject.

Run `python3 podcast_sync.py --help` for options.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, List, Optional

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import Screen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Label,
    ListItem,
    ListView,
    ProgressBar,
    RichLog,
    Static,
)

log = logging.getLogger("podcast_sync")

DEFAULT_DEVICE_PATH = "/Volumes/XTRAINERZ"
PODCASTS_DIR_NAME = "Podcasts"
AUDIO_EXTENSIONS = {".mp3", ".m4a", ".aac", ".wav", ".flac"}
ORDER_PREFIX_RE = re.compile(r"^\d{1,3}[_\-. ]+")


# --------------------------------------------------------------------------
# Filename / matching helpers
# --------------------------------------------------------------------------


def sanitize_filename(text: str) -> str:
    """Sanitize a string to be a valid FAT filename."""
    text = re.sub(r'[<>:"/\\|?*]', "", text)
    text = text.strip().replace(" ", "_")
    text = text.strip("._ ")
    return text[:180] or "untitled"


def strip_order_prefix(name: str) -> str:
    """Remove a leading `01_` / `01 - ` style ordering prefix."""
    return ORDER_PREFIX_RE.sub("", name)


def normalize_key(text: str) -> str:
    """Reduce a title or filename to a comparison key so the same episode is
    recognised whether it comes from the library or the device."""
    text = strip_order_prefix(text)
    text = Path(text).stem  # drop extension if present
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def decode_output(raw: bytes) -> str:
    """Decode bytes captured from a subprocess.

    Never decode tool output strictly: ffmpeg echoes the source file's ID3
    tags to stderr, and those tags are routinely cp1252 mislabelled as UTF-8.
    A stray byte in an episode's metadata must not take the sync down, so
    undecodable bytes become U+FFFD instead of raising.
    """
    return raw.decode("utf-8", errors="replace")


def human_size(num_bytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(num_bytes) < 1024 or unit == "GB":
            return f"{num_bytes:.1f} {unit}" if unit != "B" else f"{int(num_bytes)} B"
        num_bytes /= 1024
    return f"{num_bytes:.1f} GB"


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------


@dataclass
class Episode:
    """An episode downloaded in Apple Podcasts."""

    title: str
    podcast: str
    path: Path
    date_added: datetime
    size: int

    @property
    def device_filename(self) -> str:
        ext = self.path.suffix or ".mp3"
        return f"{sanitize_filename(self.title)}{ext}"

    @property
    def key(self) -> str:
        return normalize_key(self.title)


@dataclass
class DeviceTrack:
    """An audio file currently on the device."""

    path: Path
    size: int

    @property
    def display_name(self) -> str:
        return strip_order_prefix(self.path.stem)

    @property
    def key(self) -> str:
        return normalize_key(self.path.name)


@dataclass
class PlanItem:
    """One row in the 'device after sync' list."""

    kind: str  # "existing" | "new"
    episode: Optional[Episode] = None
    track: Optional[DeviceTrack] = None
    remove: bool = False  # existing items only
    staged_path: Optional[Path] = None  # set during sync

    @property
    def title(self) -> str:
        if self.kind == "new":
            return self.episode.title
        return self.track.display_name

    @property
    def size(self) -> int:
        return self.episode.size if self.kind == "new" else self.track.size

    @property
    def key(self) -> str:
        return self.episode.key if self.kind == "new" else self.track.key

    @property
    def base_filename(self) -> str:
        """Final filename without the ordering prefix."""
        if self.kind == "new":
            return self.episode.device_filename
        name = self.track.path.name
        return strip_order_prefix(name) or name


# --------------------------------------------------------------------------
# Apple Podcasts library
# --------------------------------------------------------------------------


class PodcastLibrary:
    """Reads downloaded episodes out of the Apple Podcasts SQLite database."""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or self._find_database()
        self.warning: Optional[str] = None

    @staticmethod
    def _find_database() -> Optional[Path]:
        group_containers = Path.home() / "Library" / "Group Containers"
        if group_containers.is_dir():
            for container in group_containers.glob("*podcasts*"):
                db_path = container / "Documents" / "MTLibrary.sqlite"
                if db_path.exists():
                    return db_path
        alt = (
            Path.home()
            / "Library"
            / "Containers"
            / "com.apple.podcasts"
            / "Data"
            / "Documents"
            / "MTLibrary.sqlite"
        )
        return alt if alt.exists() else None

    def get_recent_episodes(self, limit: int = 25) -> List[Episode]:
        """Return the most recently downloaded episodes, newest first."""
        self.warning = None
        if not self.db_path:
            self.warning = "Apple Podcasts database not found"
            return []

        query = """
            SELECT
                e.ZTITLE,
                p.ZTITLE,
                e.ZASSETURL,
                e.ZDOWNLOADDATE
            FROM ZMTEPISODE e
            JOIN ZMTPODCAST p ON e.ZPODCAST = p.Z_PK
            WHERE e.ZASSETURL IS NOT NULL
              AND e.ZASSETURL != ''
              AND e.ZDOWNLOADDATE IS NOT NULL
            ORDER BY e.ZDOWNLOADDATE DESC
            LIMIT ?
        """
        try:
            # The Podcasts app keeps the DB locked with WAL; open read-only.
            uri = f"file:{urllib.parse.quote(str(self.db_path))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                rows = conn.execute(query, (limit,)).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self.warning = f"Could not read Podcasts database: {exc}"
            log.exception("Podcasts database query failed")
            return []

        episodes: List[Episode] = []
        for episode_title, podcast_title, asset_url, download_date in rows:
            if not asset_url or not asset_url.startswith("file://"):
                continue
            file_path = Path(urllib.parse.unquote(asset_url[len("file://"):]))
            if not file_path.exists():
                log.info("Skipping missing file: %s", file_path)
                continue
            # Core Data timestamps are seconds since 2001-01-01.
            date_added = (
                datetime(2001, 1, 1) + timedelta(seconds=download_date)
                if download_date
                else datetime.now()
            )
            episodes.append(
                Episode(
                    title=episode_title or "Unknown Episode",
                    podcast=podcast_title or "Unknown Podcast",
                    path=file_path,
                    date_added=date_added,
                    size=file_path.stat().st_size,
                )
            )
        return episodes


# --------------------------------------------------------------------------
# Device
# --------------------------------------------------------------------------


class Device:
    """The XTRAINERZ mass-storage volume."""

    def __init__(self, device_path: Path):
        self.path = device_path

    @property
    def podcasts_dir(self) -> Path:
        return self.path / PODCASTS_DIR_NAME

    def is_connected(self) -> bool:
        return self.path.is_dir()

    def free_space(self) -> Optional[int]:
        try:
            return shutil.disk_usage(self.path).free
        except OSError:
            return None

    def scan(self) -> List[DeviceTrack]:
        """All audio files on the device, in current playback (name) order."""
        if not self.is_connected():
            return []
        # Podcasts/ first (that's the playback folder), then anything else.
        def order(p: Path) -> tuple:
            parts = p.relative_to(self.path).parts
            return (0 if parts[0] == PODCASTS_DIR_NAME else 1, str(p).lower())

        tracks = []
        for file_path in sorted(self.path.glob("**/*"), key=order):
            if not file_path.is_file():
                continue
            if any(part.startswith(".") for part in file_path.relative_to(self.path).parts):
                continue  # hidden files and our own temp dirs
            if file_path.suffix.lower() not in AUDIO_EXTENSIONS:
                continue
            tracks.append(DeviceTrack(path=file_path, size=file_path.stat().st_size))
        return tracks

    def eject(self) -> tuple[bool, str]:
        """Eject (preferred) or unmount the volume."""
        for verb in ("eject", "unmount"):
            try:
                result = subprocess.run(
                    ["diskutil", verb, str(self.path)],
                    capture_output=True,
                    timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return False, str(exc)
            if result.returncode == 0:
                return True, f"Device {verb}ed"
        return False, decode_output(result.stderr).strip() or "diskutil failed"


# --------------------------------------------------------------------------
# Sync engine
# --------------------------------------------------------------------------


class SyncError(Exception):
    pass


@dataclass
class SyncResult:
    copied: int = 0
    deleted: int = 0
    reordered: bool = False
    failures: List[str] = field(default_factory=list)


class SyncEngine:
    """Applies a plan to the device. Runs in a worker thread; reports through
    callbacks (which the UI marshals back onto the event loop)."""

    def __init__(
        self,
        device: Device,
        plan: List[PlanItem],
        speedup: bool,
        on_log: Callable[[str], None],
        on_progress: Callable[[float], None],
    ):
        self.device = device
        self.plan = plan
        self.speedup = speedup
        self.on_log = on_log
        self.on_progress = on_progress
        self._steps_done = 0
        self._steps_total = 1

    def _step(self, count: int = 1) -> None:
        self._steps_done += count
        self.on_progress(min(1.0, self._steps_done / self._steps_total))

    def _check_device(self) -> None:
        if not self.device.is_connected():
            raise SyncError("Device disconnected mid-sync!")

    def run(self) -> SyncResult:
        result = SyncResult()
        deletions = [i for i in self.plan if i.kind == "existing" and i.remove]
        additions = [i for i in self.plan if i.kind == "new"]
        keepers = [i for i in self.plan if not (i.kind == "existing" and i.remove)]

        self._steps_total = max(
            1, len(deletions) + len(additions) * 3 + len(keepers) * 2 + 1
        )

        if self.speedup and additions and shutil.which("ffmpeg") is None:
            raise SyncError(
                "ffmpeg not found in PATH — install it (brew install ffmpeg) "
                "or run with --no-speedup"
            )

        self._check_device()
        podcasts_dir = self.device.podcasts_dir
        incoming = podcasts_dir / ".sync_incoming"
        holding = podcasts_dir / ".sync_tmp"
        # Clear leftovers from an interrupted previous run.
        for leftover in (incoming, holding):
            if leftover.exists():
                shutil.rmtree(leftover, ignore_errors=True)

        # Phase 1: deletions
        for item in deletions:
            self._check_device()
            try:
                item.track.path.unlink()
                result.deleted += 1
                self.on_log(f"[red]Deleted[/red] {item.title}")
            except OSError as exc:
                result.failures.append(f"delete {item.title}: {exc}")
                self.on_log(f"[red]Failed to delete {item.title}: {exc}[/red]")
            self._step()

        # Phase 2: convert + copy new episodes into a staging dir on the device
        if additions:
            podcasts_dir.mkdir(parents=True, exist_ok=True)
            incoming.mkdir(parents=True, exist_ok=True)
        failed_additions = []
        for index, item in enumerate(additions):
            self._check_device()
            try:
                staged = self._prepare_episode(item, incoming, index)
                item.staged_path = staged
                result.copied += 1
                self.on_log(f"[green]Copied[/green] {item.title}")
            except (OSError, SyncError, subprocess.SubprocessError) as exc:
                result.failures.append(f"copy {item.title}: {exc}")
                failed_additions.append(item)
                self.on_log(f"[red]Failed: {item.title}: {exc}[/red]")
                self._step(3)
        keepers = [i for i in keepers if i not in failed_additions]

        # Phase 3: enforce playback order. Most MP3 players (XTRAINERZ
        # included) play in FAT directory order, so we re-create every entry
        # in the desired order and add NN_ prefixes for players that sort by
        # name. Moves are same-volume renames — fast, no data rewrite.
        self.on_log("Setting playback order…")
        podcasts_dir.mkdir(parents=True, exist_ok=True)
        holding.mkdir(parents=True, exist_ok=True)
        width = max(2, len(str(len(keepers))))
        moved: List[tuple[PlanItem, Path]] = []
        for idx, item in enumerate(keepers):
            self._check_device()
            source = item.staged_path if item.kind == "new" else item.track.path
            held = holding / f"{idx:04d}_{source.name}"
            shutil.move(str(source), str(held))
            moved.append((item, held))
            self._step()

        used_names: set = set()
        for idx, (item, held) in enumerate(moved, start=1):
            self._check_device()
            base = strip_order_prefix(item.base_filename) or item.base_filename
            final_name = f"{idx:0{width}d}_{base}"
            if final_name.lower() in used_names:
                stem, ext = os.path.splitext(final_name)
                final_name = f"{stem}_{idx}{ext}"
            used_names.add(final_name.lower())
            shutil.move(str(held), str(podcasts_dir / final_name))
            self._step()
        result.reordered = bool(moved)

        # Clean up staging dirs and any directories emptied by consolidation.
        for d in (incoming, holding):
            shutil.rmtree(d, ignore_errors=True)
        self._remove_empty_dirs()

        self.on_log("Flushing writes to device…")
        try:
            os.sync()
        except AttributeError:
            pass
        self._step()
        self.on_progress(1.0)
        return result

    def _prepare_episode(self, item: PlanItem, incoming: Path, index: int) -> Path:
        """Convert (optionally) and copy one episode onto the device."""
        source = item.episode.path
        if not source.exists():
            raise SyncError("source file missing (deleted from Podcasts app?)")
        # Index prefix keeps staging names unique even for duplicate titles.
        target = incoming / f"{index:04d}_{item.base_filename}"

        if not self.speedup:
            self._step()  # no conversion step
            shutil.copy2(source, target)
            self._step(2)
            return target

        self.on_log(f"Converting to 2x speed: {item.title}")
        with tempfile.NamedTemporaryFile(suffix=source.suffix, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-i", str(source),
                    "-filter:a", "atempo=2.0",
                    "-vn",
                    "-y",
                    str(tmp_path),
                ],
                capture_output=True,
            )
            if proc.returncode != 0:
                stderr = decode_output(proc.stderr).strip()
                tail = stderr.splitlines()[-1] if stderr else "unknown error"
                raise SyncError(f"ffmpeg failed: {tail}")
            self._step()
            shutil.copy2(tmp_path, target)
            self._step(2)
            return target
        finally:
            tmp_path.unlink(missing_ok=True)

    def _remove_empty_dirs(self) -> None:
        """Remove directories left empty after consolidating into Podcasts/."""
        for dirpath, dirnames, filenames in os.walk(self.device.path, topdown=False):
            path = Path(dirpath)
            if path in (self.device.path, self.device.podcasts_dir):
                continue
            if any(part.startswith(".") for part in path.relative_to(self.device.path).parts):
                continue
            try:
                if not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                pass


# --------------------------------------------------------------------------
# UI widgets
# --------------------------------------------------------------------------


class LibraryList(ListView):
    """Library pane; space or enter queues/unqueues the highlighted episode."""

    BINDINGS = [Binding("space", "select_cursor", "Queue/unqueue", show=False)]


class DeviceList(ListView):
    """Device pane; space toggles deletion, brackets reorder."""

    BINDINGS = [
        Binding("space", "select_cursor", "Toggle delete", show=False),
        Binding("left_square_bracket,ctrl+up", "move_up", "Move up", key_display="["),
        Binding(
            "right_square_bracket,ctrl+down", "move_down", "Move down", key_display="]"
        ),
    ]

    def action_move_up(self) -> None:
        self.screen.move_device_item(-1)

    def action_move_down(self) -> None:
        self.screen.move_device_item(1)


class EpisodeItem(ListItem):
    def __init__(self, episode: Episode, status: str):
        super().__init__()
        self.episode = episode
        self.status = status  # "", "queued", "on-device"

    def compose(self) -> ComposeResult:
        marker = {
            "queued": "[bold green]+ [/bold green]",
            "on-device": "[dim]✓ [/dim]",
        }.get(self.status, "  ")
        suffix = {
            "queued": " [bold green](queued)[/bold green]",
            "on-device": " [dim](on device)[/dim]",
        }.get(self.status, "")
        e = self.episode
        yield Label(f"{marker}{e.title}{suffix}", classes="item-title")
        yield Label(
            f"   [dim]{e.podcast} · {e.date_added:%Y-%m-%d} · {human_size(e.size)}[/dim]"
        )


class PlanListItem(ListItem):
    def __init__(self, item: PlanItem, position: Optional[int]):
        super().__init__()
        self.plan_item = item
        self.position = position  # playback position, None if being deleted

    def compose(self) -> ComposeResult:
        item = self.plan_item
        if item.kind == "existing" and item.remove:
            yield Label(f" ✗ [red strike]{item.title}[/red strike]", classes="item-title")
            yield Label("   [red dim]will be deleted (space to keep)[/red dim]")
        else:
            tag = " [bold yellow]NEW[/bold yellow]" if item.kind == "new" else ""
            yield Label(f"[bold]{self.position:>2}.[/bold] {item.title}{tag}", classes="item-title")
            yield Label(f"    [dim]{human_size(item.size)}[/dim]")


# --------------------------------------------------------------------------
# Screens
# --------------------------------------------------------------------------


class WaitingScreen(Screen):
    """Shown until the device is plugged in and mounted."""

    BINDINGS = [Binding("q", "app.quit", "Quit")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Vertical(
            Static("🎧", id="wait-icon"),
            Static("Waiting for XTRAINERZ…", id="wait-title"),
            Static(
                f"Plug in the device. Watching {self.app.device.path}",
                id="wait-detail",
            ),
            id="wait-box",
        )
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(0.5, self._poll)
        self._poll()

    def _poll(self) -> None:
        if self.app.device.is_connected():
            self.app.device_ready()


class MainScreen(Screen):
    """Library vs device, with queue / delete / reorder."""

    BINDINGS = [
        Binding("q", "app.quit", "Quit"),
        Binding("s", "sync", "Sync"),
        Binding("x", "toggle_speedup", "2x speed on/off"),
        Binding("r", "refresh", "Rescan"),
        Binding("tab", "switch_pane", "Switch pane"),
    ]

    def action_switch_pane(self) -> None:
        self.focus_next()

    def __init__(self, episodes: List[Episode], plan: List[PlanItem]):
        super().__init__()
        self.episodes = episodes
        self.plan = plan
        self.dirty = False

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="panes"):
            with Vertical(classes="pane"):
                yield Static("  Library — Apple Podcasts", classes="pane-title")
                yield LibraryList(id="library")
            with Vertical(classes="pane"):
                yield Static("  Device — after sync", classes="pane-title")
                yield DeviceList(id="device")
        yield Static(id="summary")
        yield Footer()

    def on_mount(self) -> None:
        self.rebuild()
        if self.app.library.warning:
            self.notify(self.app.library.warning, severity="warning", timeout=8)
        self.query_one("#library").focus()

    # ---- state helpers ----

    def _on_device_keys(self) -> set:
        return {
            i.key
            for i in self.plan
            if i.kind == "new" or (i.kind == "existing" and not i.remove)
        }

    def _queued_keys(self) -> set:
        return {i.key for i in self.plan if i.kind == "new"}

    def rebuild(self) -> None:
        """Re-render both lists, preserving highlight positions."""
        queued = self._queued_keys()
        on_device = self._on_device_keys()

        library = self.query_one("#library", ListView)
        lib_index = library.index
        library.clear()
        items = []
        for episode in self.episodes:
            if episode.key in queued:
                status = "queued"
            elif episode.key in on_device:
                status = "on-device"
            else:
                status = ""
            items.append(EpisodeItem(episode, status))
        library.extend(items)
        if items:
            library.index = min(lib_index or 0, len(items) - 1)

        device_list = self.query_one("#device", ListView)
        dev_index = device_list.index
        device_list.clear()
        position = 0
        plan_items = []
        for item in self.plan:
            if item.kind == "existing" and item.remove:
                plan_items.append(PlanListItem(item, None))
            else:
                position += 1
                plan_items.append(PlanListItem(item, position))
        device_list.extend(plan_items)
        if plan_items:
            device_list.index = min(dev_index or 0, len(plan_items) - 1)

        self._update_summary()

    def _update_summary(self) -> None:
        additions = [i for i in self.plan if i.kind == "new"]
        deletions = [i for i in self.plan if i.kind == "existing" and i.remove]
        kept = len(self.plan) - len(additions) - len(deletions)
        add_size = human_size(sum(i.size for i in additions))
        free = self.app.device.free_space()
        free_text = f" · free {human_size(free)}" if free is not None else ""
        speed = "[green]ON[/green]" if self.app.speedup else "[dim]off[/dim]"
        self.query_one("#summary", Static).update(
            f" Add [bold]{len(additions)}[/bold] ({add_size}) · "
            f"Delete [bold]{len(deletions)}[/bold] · Keep {kept}{free_text} · "
            f"2x speed: {speed} · press [bold]s[/bold] to sync"
        )

    # ---- events / actions ----

    @on(ListView.Selected, "#library")
    def on_library_selected(self, event: ListView.Selected) -> None:
        episode = event.item.episode
        # Unqueue if already queued.
        for item in list(self.plan):
            if item.kind == "new" and item.key == episode.key:
                self.plan.remove(item)
                self.dirty = True
                self.rebuild()
                return
        if episode.key in self._on_device_keys():
            self.notify("Already on the device", timeout=3)
            return
        self.plan.append(PlanItem(kind="new", episode=episode))
        self.dirty = True
        self.rebuild()

    @on(ListView.Selected, "#device")
    def on_device_selected(self, event: ListView.Selected) -> None:
        item = event.item.plan_item
        if item.kind == "existing":
            item.remove = not item.remove
        else:
            self.plan.remove(item)  # unqueue a NEW item
        self.dirty = True
        self.rebuild()

    def move_device_item(self, delta: int) -> None:
        device_list = self.query_one("#device", ListView)
        index = device_list.index
        if index is None:
            return
        new_index = index + delta
        if not (0 <= new_index < len(self.plan)):
            return
        self.plan[index], self.plan[new_index] = self.plan[new_index], self.plan[index]
        self.dirty = True
        self.rebuild()
        device_list.index = new_index

    def action_toggle_speedup(self) -> None:
        self.app.speedup = not self.app.speedup
        self._update_summary()

    def action_refresh(self) -> None:
        self.app.reload_data()

    def action_sync(self) -> None:
        additions = [i for i in self.plan if i.kind == "new"]
        deletions = [i for i in self.plan if i.kind == "existing" and i.remove]
        if not self.dirty and not additions and not deletions:
            self.notify("Nothing to sync — no changes made", timeout=4)
            return
        free = self.app.device.free_space()
        needed = sum(i.size for i in additions)
        # 2x speedup roughly halves duration; still be conservative.
        if free is not None and needed > free:
            self.notify(
                f"Not enough space: need {human_size(needed)}, "
                f"only {human_size(free)} free",
                severity="error",
                timeout=8,
            )
            return
        self.app.push_screen(SyncScreen(self.plan))


class SyncScreen(Screen):
    """Runs the sync in a worker and shows progress, then offers eject."""

    def __init__(self, plan: List[PlanItem]):
        super().__init__()
        self.plan = plan
        self.finished = False

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(" Syncing…", id="sync-title")
        yield ProgressBar(total=100, show_eta=False, id="sync-progress")
        yield RichLog(markup=True, wrap=True, id="sync-log")
        with Horizontal(id="sync-buttons"):
            yield Button("⏏ Eject device", id="eject-btn", variant="primary")
            yield Button("Keep mounted", id="keep-btn")
            yield Button("Back", id="back-btn")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#sync-buttons").display = False
        self.run_sync()

    @work(thread=True, exclusive=True)
    def run_sync(self) -> None:
        app = self.app

        def emit_log(message: str) -> None:
            app.call_from_thread(self.query_one("#sync-log", RichLog).write, message)

        def emit_progress(fraction: float) -> None:
            app.call_from_thread(
                self.query_one("#sync-progress", ProgressBar).update,
                progress=fraction * 100,
            )

        engine = SyncEngine(
            device=app.device,
            plan=self.plan,
            speedup=app.speedup,
            on_log=emit_log,
            on_progress=emit_progress,
        )
        try:
            result = engine.run()
        except SyncError as exc:
            app.call_from_thread(self._sync_failed, str(exc))
            return
        except Exception:
            log.exception("Unexpected sync failure")
            app.call_from_thread(self._sync_failed, "Unexpected error — see podcast_sync.log")
            return
        app.call_from_thread(self._sync_done, result)

    def _sync_done(self, result: SyncResult) -> None:
        self.finished = True
        title = self.query_one("#sync-title", Static)
        summary = f"copied {result.copied}, deleted {result.deleted}"
        if result.failures:
            title.update(
                f" [yellow]Sync finished with {len(result.failures)} problem(s)[/yellow] — {summary}"
            )
        else:
            title.update(f" [green]Sync complete[/green] — {summary}, order set")
        log_widget = self.query_one("#sync-log", RichLog)
        for failure in result.failures:
            log_widget.write(f"[red]• {failure}[/red]")
        log_widget.write("\n[bold]Eject the device, or keep it mounted?[/bold]")
        buttons = self.query_one("#sync-buttons")
        buttons.display = True
        self.query_one("#eject-btn", Button).focus()

    def _sync_failed(self, message: str) -> None:
        self.finished = True
        self.query_one("#sync-title", Static).update(f" [red]Sync failed:[/red] {message}")
        buttons = self.query_one("#sync-buttons")
        buttons.display = True
        self.query_one("#back-btn", Button).focus()

    @on(Button.Pressed, "#eject-btn")
    def on_eject(self) -> None:
        ok, message = self.app.device.eject()
        if ok:
            self.app.exit(message="✅ Synced and ejected — safe to unplug.")
        else:
            self.notify(f"Eject failed: {message}", severity="error", timeout=8)

    @on(Button.Pressed, "#keep-btn")
    def on_keep(self) -> None:
        self.app.exit(message="✅ Synced. Device is still mounted.")

    @on(Button.Pressed, "#back-btn")
    def on_back(self) -> None:
        self.app.pop_screen()
        self.app.reload_data()


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------


class PodcastSyncApp(App):
    TITLE = "Podcast Sync — XTRAINERZ"

    CSS = """
    #panes { height: 1fr; }
    .pane { width: 1fr; border: round $primary; }
    .pane:focus-within { border: round $accent; }
    .pane-title { background: $primary; color: $text; text-style: bold; }
    ListView { height: 1fr; background: transparent; }
    ListItem { padding: 0 1; }
    #summary { height: 1; background: $boost; }

    #wait-box { align: center middle; height: 1fr; }
    #wait-icon { text-align: center; }
    #wait-title { text-align: center; text-style: bold; }
    #wait-detail { text-align: center; color: $text-muted; }

    #sync-title { height: 1; text-style: bold; }
    #sync-progress { margin: 1; }
    #sync-log { height: 1fr; border: round $primary; }
    #sync-buttons { height: auto; align: center middle; }
    #sync-buttons Button { margin: 0 2; }
    """

    def __init__(
        self,
        device_path: Path,
        db_path: Optional[Path],
        limit: int,
        speedup: bool,
    ):
        super().__init__()
        self.device = Device(device_path)
        self.library = PodcastLibrary(db_path)
        self.limit = limit
        self.speedup = speedup

    def on_mount(self) -> None:
        if self.device.is_connected():
            self.device_ready()
        else:
            self.push_screen(WaitingScreen())

    def device_ready(self) -> None:
        """Device is mounted: load everything and show the main screen."""
        episodes = self.library.get_recent_episodes(self.limit)
        plan = [
            PlanItem(kind="existing", track=track) for track in self.device.scan()
        ]
        while isinstance(self.screen, (WaitingScreen, MainScreen)):
            self.pop_screen()
        self.push_screen(MainScreen(episodes, plan))

    def reload_data(self) -> None:
        self.device_ready()


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Sync Apple Podcasts episodes to an Aftershokz XTRAINERZ."
    )
    parser.add_argument(
        "--device",
        default=os.environ.get("PODCAST_SYNC_DEVICE", DEFAULT_DEVICE_PATH),
        help=f"Device mount point (default: {DEFAULT_DEVICE_PATH})",
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("PODCAST_SYNC_DB"),
        help="Path to Apple Podcasts MTLibrary.sqlite (default: auto-detect)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=25,
        help="How many recent episodes to show (default: 25)",
    )
    parser.add_argument(
        "--no-speedup",
        action="store_true",
        help="Copy audio as-is instead of converting to 2x speed",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        filename="podcast_sync.log",
        filemode="w",
    )

    app = PodcastSyncApp(
        device_path=Path(args.device),
        db_path=Path(args.db) if args.db else None,
        limit=args.limit,
        speedup=not args.no_speedup,
    )
    app.run()


if __name__ == "__main__":
    main()
