import os
from pathlib import Path
import runpy
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

SOURCE = Path(__file__).resolve().parents[1] / "Save Backups"
sys.path.insert(0, str(SOURCE))
import ark_runtime as runtime

setup = runpy.run_path(str(SOURCE / "ark_setup.pyw"))
app = runpy.run_path(str(SOURCE / "ark_save_gui.pyw"))


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=SOURCE.parent)
        self.addCleanup(tmp.cleanup)
        self.game = Path(tmp.name) / "测试 游戏"
        exe = self.game / runtime.GAME
        exe.parent.mkdir(parents=True)
        exe.touch()
        self.home = self.game / "Save Backups"
        self.home.mkdir()
        self.zip = Path(tmp.name) / "portable.zip"
        with zipfile.ZipFile(self.zip, "w") as bundle:
            bundle.writestr("ARKSaveManager/ARKSaveManager.exe", "fixture")
            bundle.writestr("ARKSaveManager/_internal/example", "fixture")

    def test_preserve_config_and_idempotent_install(self):
        archive = self.home / "自选目录"
        archive.mkdir()
        keep = archive / "retention.json"
        keep.write_text("retain")
        runtime.atomic(self.home / "locations.json", {"game": str(self.game), "archive": str(archive)})
        with patch.object(runtime, "task_action", return_value="Missing\nMissing"), \
                patch.object(runtime, "enable_and_verify") as enable:
            for _ in range(2):
                program, _ = setup["install"](self.game, self.zip, False)
                self.assertEqual(program.read_text(), "fixture")
                enable.assert_called_with(self.home, program)
        self.assertEqual(keep.read_text(), "retain")
        self.assertFalse((self.home / "Auto Backups").exists())

    def test_conflict_no_write(self):
        with patch.object(runtime, "task_action", return_value="Elsewhere\nElsewhere"):
            with self.assertRaises(ValueError):
                setup["install"](self.game, self.zip, False)
        self.assertFalse(any(self.home.iterdir()))

    def test_invalid_game(self):
        with self.assertRaises(ValueError):
            setup["destination"](self.home)

    def test_heartbeat_and_startup(self):
        runtime.heartbeat(self.home)
        self.assertTrue(runtime.watching(self.home, sys.executable))
        self.assertFalse(runtime.watching(self.home, sys.executable, time.time()+1))
        self.assertFalse(runtime.watching(self.home, self.home / "other.exe"))
        with patch.object(runtime, "task_action", return_value="Ready\nRunning"), \
                patch.object(runtime, "watching", return_value=False), patch("time.sleep"):
            with self.assertRaises(RuntimeError):
                runtime.enable_and_verify(self.home)

    def test_restart_between_polls(self):
        starts = app["new_session"]
        self.assertTrue(starts(set(), {15}))
        self.assertFalse(starts({15}, {15, 16}))
        self.assertFalse(starts({15, 16}, {16}))
        self.assertTrue(starts({16}, {17}))
        self.assertFalse(starts({17}, set()))
        self.assertTrue(starts(set(), {18}))


if __name__ == "__main__":
    unittest.main()
