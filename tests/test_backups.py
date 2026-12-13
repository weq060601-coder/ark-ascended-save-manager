"""Run with Python 3.12+ on Windows. All save data is synthetic."""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Save Backups"))
import ark_save_backup as backup


class BackupTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(work.cleanup)
        self.saved = Path(work.name) / "Saved"
        self.archive = Path(work.name) / "archive"
        self.archive.mkdir()
        self.worlds = {}
        for name in ("North_WP", "South_WP"):
            world = self.saved / backup.map_folder(name) / (name + ".ark")
            world.parent.mkdir(parents=True)
            world.write_bytes(b"initial")
            os.utime(world, (time.time() - 7200,) * 2)
            self.worlds[name] = world
        self.world = self.worlds["North_WP"]
        self.shared = self.saved / "SaveGames" / "example.sav"
        self.shared.parent.mkdir()
        self.shared.write_bytes(b"shared")

    def auto(self):
        return backup.backup_with_retry(self.saved, self.archive, "auto")

    def test_auto_skips_ambiguous_and_unchanged(self):
        self.assertIsNone(self.auto())
        self.world.write_bytes(b"north")
        first = self.auto()
        self.assertEqual(backup.snapshot_maps(backup.read_json(first / "snapshot.json")), ["North_WP"])
        self.assertFalse((first / "Saved" / backup.map_folder("South_WP")).exists())
        self.assertIsNone(self.auto())
        self.worlds["South_WP"].write_bytes(b"south")
        self.assertIsNone(self.auto())
        self.assertEqual(backup.snapshots(self.archive), [first])

    def test_wal_and_scoped_restore(self):
        self.world.unlink()
        db = sqlite3.connect(self.world)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE world(value TEXT)")
            db.execute("INSERT INTO world VALUES ('original')")
            db.commit()
            os.utime(self.world, (time.time() - 7200,) * 2)
            first = self.auto()
        finally:
            db.close()
        self.world.write_bytes(b"new")
        self.shared.write_bytes(b"changed")
        with patch.object(backup, "game_is_running", return_value=True):
            with self.assertRaises(RuntimeError):
                backup.restore_snapshot(self.saved, self.archive, first, "North_WP")
        with patch.object(backup, "game_is_running", return_value=False):
            rescue = backup.restore_snapshot(self.saved, self.archive, first, "North_WP")
        self.assertEqual((rescue / "Saved" / self.world.relative_to(self.saved)).read_bytes(), b"new")
        self.assertEqual(self.shared.read_bytes(), b"shared")
        self.assertEqual(self.worlds["South_WP"].read_bytes(), b"initial")
        db = sqlite3.connect(self.world)
        try:
            self.assertEqual(db.execute("SELECT value FROM world").fetchone(), ("original",))
        finally:
            db.close()

    def test_retention(self):
        self.world.write_bytes(b"first")
        first = self.auto()
        manual = backup.backup_with_retry(self.saved, self.archive, "manual")
        self.world.write_bytes(b"second")
        second = self.auto()
        self.assertTrue(first.exists())
        backup.save_policy(self.archive, backup.Retention(mode="count", count=1))
        self.assertTrue(first.exists())
        self.world.write_bytes(b"third")
        third = self.auto()
        self.assertEqual(set(backup.snapshots(self.archive)), {manual, third})
        self.assertFalse(second.exists())
        self.assertEqual((third / "Saved/SaveGames/example.sav").read_bytes(), b"shared")


if __name__ == "__main__":
    unittest.main()
