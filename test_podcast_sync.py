#!/usr/bin/env python3
"""Unit tests for podcast_sync — run with: python3 test_podcast_sync.py"""

import os
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from podcast_sync import (
    Device,
    DeviceTrack,
    Episode,
    PlanItem,
    SyncEngine,
    normalize_key,
    sanitize_filename,
    strip_order_prefix,
)


class HelperTests(unittest.TestCase):
    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("Hello: World?"), "Hello_World")
        self.assertEqual(sanitize_filename("  .dots.  "), "dots")
        self.assertEqual(sanitize_filename("a/b\\c"), "abc")
        self.assertTrue(len(sanitize_filename("x" * 500)) <= 180)
        self.assertEqual(sanitize_filename(""), "untitled")

    def test_strip_order_prefix(self):
        self.assertEqual(strip_order_prefix("01_Episode.mp3"), "Episode.mp3")
        self.assertEqual(strip_order_prefix("12 - Episode.mp3"), "Episode.mp3")
        self.assertEqual(strip_order_prefix("003. Episode.mp3"), "Episode.mp3")
        self.assertEqual(strip_order_prefix("Episode.mp3"), "Episode.mp3")
        # A year is not an order prefix
        self.assertEqual(strip_order_prefix("2026_Review.mp3"), "2026_Review.mp3")

    def test_normalize_key_matches_library_to_device(self):
        # library title vs the filename it becomes on the device
        self.assertEqual(
            normalize_key("Why The Sky Is Blue?"),
            normalize_key("04_Why_The_Sky_Is_Blue.mp3"),
        )
        self.assertNotEqual(normalize_key("Episode 1"), normalize_key("Episode 2"))


class SyncEngineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.device_path = self.root / "XTRAINERZ"
        (self.device_path / "Podcasts").mkdir(parents=True)
        self.library_dir = self.root / "library"
        self.library_dir.mkdir()
        self.logs = []

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _episode(self, title, data=b"x" * 100):
        path = self.library_dir / f"{title}.mp3"
        path.write_bytes(data)
        return Episode(
            title=title,
            podcast="Test",
            path=path,
            date_added=datetime(2026, 1, 1),
            size=len(data),
        )

    def _track(self, name, data=b"y" * 100):
        path = self.device_path / "Podcasts" / name
        path.write_bytes(data)
        return DeviceTrack(path=path, size=len(data))

    def _run(self, plan):
        engine = SyncEngine(
            device=Device(self.device_path),
            plan=plan,
            speedup=False,
            on_log=self.logs.append,
            on_progress=lambda f: None,
        )
        return engine.run()

    def _device_files(self):
        return sorted(
            p.name
            for p in (self.device_path / "Podcasts").iterdir()
            if p.is_file() and not p.name.startswith(".")
        )

    def test_add_delete_reorder(self):
        keep = self._track("01_Keep_Me.mp3")
        remove = self._track("02_Remove_Me.mp3")
        new = self._episode("Brand New Episode")
        plan = [
            PlanItem(kind="new", episode=new),
            PlanItem(kind="existing", track=keep),
            PlanItem(kind="existing", track=remove, remove=True),
        ]
        result = self._run(plan)
        self.assertEqual(result.copied, 1)
        self.assertEqual(result.deleted, 1)
        self.assertEqual(result.failures, [])
        self.assertEqual(
            self._device_files(),
            ["01_Brand_New_Episode.mp3", "02_Keep_Me.mp3"],
        )

    def test_missing_source_is_reported_not_fatal(self):
        good = self._episode("Good One")
        bad = self._episode("Bad One")
        bad.path.unlink()
        plan = [
            PlanItem(kind="new", episode=bad),
            PlanItem(kind="new", episode=good),
        ]
        result = self._run(plan)
        self.assertEqual(result.copied, 1)
        self.assertEqual(len(result.failures), 1)
        self.assertEqual(self._device_files(), ["01_Good_One.mp3"])

    def test_duplicate_titles_get_unique_names(self):
        a = self._episode("Same Title")
        b_path = self.library_dir / "same2.mp3"
        b_path.write_bytes(b"z" * 50)
        b = Episode("Same Title", "Other", b_path, datetime(2026, 1, 2), 50)
        # Different staging names required: second copy would overwrite first
        # in staging, so dedupe happens at final rename.
        plan = [PlanItem(kind="new", episode=a), PlanItem(kind="new", episode=b)]
        result = self._run(plan)
        files = self._device_files()
        self.assertEqual(len(files), len(set(files)))

    def test_reorder_only(self):
        t1 = self._track("01_First.mp3")
        t2 = self._track("02_Second.mp3")
        plan = [
            PlanItem(kind="existing", track=t2),
            PlanItem(kind="existing", track=t1),
        ]
        result = self._run(plan)
        self.assertTrue(result.reordered)
        self.assertEqual(self._device_files(), ["01_Second.mp3", "02_First.mp3"])

    def test_consolidates_files_outside_podcasts_dir(self):
        stray_dir = self.device_path / "Music"
        stray_dir.mkdir()
        stray = stray_dir / "Song.mp3"
        stray.write_bytes(b"s" * 10)
        plan = [PlanItem(kind="existing", track=DeviceTrack(path=stray, size=10))]
        self._run(plan)
        self.assertEqual(self._device_files(), ["01_Song.mp3"])
        self.assertFalse(stray_dir.exists())


class SpeedupConversionTests(unittest.TestCase):
    """ffmpeg echoes the source file's ID3 tags to stderr. Those tags are not
    guaranteed to be UTF-8, so neither is its output."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.device_path = self.root / "XTRAINERZ"
        (self.device_path / "Podcasts").mkdir(parents=True)
        self.library_dir = self.root / "library"
        self.library_dir.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.logs = []
        self._old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.bin_dir}{os.pathsep}{self._old_path}"

    def tearDown(self):
        os.environ["PATH"] = self._old_path
        shutil.rmtree(self.root, ignore_errors=True)

    def _fake_ffmpeg(self, exit_code=0):
        """Stand-in ffmpeg emitting a lone 0xe2 on stderr, as a cp1252 tag does."""
        script = self.bin_dir / "ffmpeg"
        script.write_text(
            "#!/bin/sh\n"
            "printf 'Metadata:\\n  title : Caf\\342 Talk \\342 Ep 3\\n' >&2\n"
            'out=""\n'
            'for a in "$@"; do out="$a"; done\n'
            f'[ {exit_code} -eq 0 ] && printf converted > "$out"\n'
            f"exit {exit_code}\n"
        )
        script.chmod(0o755)

    def _episode(self, title):
        path = self.library_dir / f"{title}.mp3"
        path.write_bytes(b"x" * 100)
        return Episode(
            title=title,
            podcast="Test",
            path=path,
            date_added=datetime(2026, 1, 1),
            size=100,
        )

    def _run(self, plan):
        engine = SyncEngine(
            device=Device(self.device_path),
            plan=plan,
            speedup=True,
            on_log=self.logs.append,
            on_progress=lambda f: None,
        )
        return engine.run()

    def _device_files(self):
        return sorted(
            p.name
            for p in (self.device_path / "Podcasts").iterdir()
            if p.is_file() and not p.name.startswith(".")
        )

    def test_non_utf8_ffmpeg_output_does_not_break_sync(self):
        self._fake_ffmpeg(exit_code=0)
        plan = [PlanItem(kind="new", episode=self._episode("Cafe Talk"))]
        result = self._run(plan)
        self.assertEqual(result.failures, [])
        self.assertEqual(result.copied, 1)
        self.assertEqual(self._device_files(), ["01_Cafe_Talk.mp3"])

    def test_non_utf8_ffmpeg_failure_is_reported_not_fatal(self):
        self._fake_ffmpeg(exit_code=1)
        good = self._episode("Good One")
        plan = [PlanItem(kind="new", episode=good)]
        result = self._run(plan)
        # ffmpeg genuinely failed: one reported failure, no crash, sync completes.
        self.assertEqual(result.copied, 0)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("ffmpeg failed", result.failures[0])

    def test_eject_reports_non_utf8_diskutil_error(self):
        """diskutil echoes the volume name; not guaranteed to be UTF-8 either."""
        script = self.bin_dir / "diskutil"
        script.write_text(
            "#!/bin/sh\n"
            "printf 'Unmount failed for /Volumes/Caf\\342\\n' >&2\n"
            "exit 1\n"
        )
        script.chmod(0o755)
        ok, message = Device(self.device_path).eject()
        self.assertFalse(ok)
        self.assertIn("Unmount failed", message)


if __name__ == "__main__":
    unittest.main(verbosity=2)
