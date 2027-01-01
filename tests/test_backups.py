"""Run with Python 3.12+ on Windows. All save data is synthetic."""
import os
import sqlite3
import struct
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

    def write_world(self, value):
        with sqlite3.connect(self.world) as db:
            db.execute("CREATE TABLE IF NOT EXISTS game(value TEXT)")
            db.execute("INSERT INTO game VALUES (?)", (value,))
        db.close()

    def auto(self):
        return backup.backup_with_retry(self.saved, self.archive, "auto")

    def test_auto_follows_newest_world_and_skips_unchanged(self):
        self.assertIsNone(self.auto())
        self.world.unlink()
        self.write_world("north")
        first = self.auto()
        self.assertEqual(backup.snapshot_maps(backup.read_json(first / "snapshot.json")), ["North_WP"])
        self.assertFalse((first / "Saved" / backup.map_folder("South_WP")).exists())
        self.assertIsNone(self.auto())
        self.world = self.worlds["South_WP"]
        self.world.unlink()
        self.write_world("south")
        os.utime(self.worlds["North_WP"], (time.time()-3,)*2)
        second = self.auto()
        self.assertEqual(backup.manifest(second)["map"], "South_WP")
        self.assertEqual(len(backup.snapshots(self.archive)), 2)

    def test_wal_and_scoped_restore(self):
        self.world.unlink()
        db = sqlite3.connect(self.world)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE game(value TEXT)")
            db.execute("INSERT INTO game VALUES ('original')")
            db.commit()
            os.utime(self.world, (time.time() - 7200,) * 2)
            first = self.auto()
            info = backup.manifest(first)
            written = backup.world_write_time(info, "North_WP")
            wal = self.world.with_name(self.world.name + "-wal")
            self.assertEqual(written, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(wal.stat().st_mtime)))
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
            self.assertEqual(db.execute("SELECT value FROM game").fetchone(), ("original",))
        finally:
            db.close()

    def test_profile_only_change_preserves_world_time(self):
        self.world.unlink()
        self.write_world("unchanged")
        first = backup.manifest(self.auto())
        self.shared.write_bytes(b"new data")
        second = backup.manifest(self.auto())
        key = backup.world_file(first, "North_WP")
        self.assertEqual(first["files"][key], second["files"][key])
        self.assertEqual(backup.world_write_time(first, "North_WP"), backup.world_write_time(second, "North_WP"))
        second["source"][key] = [0]
        self.assertEqual(backup.world_write_time(second, "North_WP"), "未知")

    def test_riding_notice_requires_player_reference_to_qilin(self):
        self.world.unlink()
        header = b"\x10\0"
        for field_id, field in ((b"Ride", b"SavedRidingDino\0"), (b"Type", b"ObjectProperty\0")):
            header += field_id + len(field).to_bytes(4, "little") + field
        actor = bytes(range(16))
        player = bytes(20) + b"PlayerPawnTest_Male_C_1\0"
        mount = bytes(20) + b"Qilin_Character_BP_C_1\0"
        reference = b"Ride" + bytes(4) + b"Type" + bytes(8) + b"\x12" + bytes(6) + actor
        db = sqlite3.connect(self.world)
        try:
            db.execute("CREATE TABLE custom(key TEXT, value BLOB)")
            db.execute("INSERT INTO custom VALUES ('SaveHeader', ?)", (header,))
            db.execute("CREATE TABLE game(key BLOB PRIMARY KEY, value BLOB)")
            db.execute("INSERT INTO game VALUES (?, ?)", (actor, mount))
            db.execute("INSERT INTO game VALUES (?, ?)", (bytes(16), player))
            db.commit()
            unmounted = self.auto()
            db.execute("UPDATE game SET value=? WHERE key=?", (player + reference, bytes(16)))
            db.commit()
            mounted = backup.make_backup(self.saved, self.archive, "before-restore", "North_WP", raw=True)
        finally:
            db.close()
        self.assertEqual(backup.riding_notice(unmounted, backup.manifest(unmounted), "North_WP"), "")
        self.assertIn("1 名角色骑着麒麟", backup.riding_notice(mounted, backup.manifest(mounted), "North_WP"))

    def test_leash_repair_is_opt_in_and_changes_only_distant_qilin(self):
        self.world.unlink()
        names = ["/Game/Extinction/Structures/DinoLeash/Structure_DinoLeash.Structure_DinoLeash_C",
                 "/Game/Dragontopia/Dragons/Qilin/Qilin_Character_BP.Qilin_Character_BP_C",
                 "Activated", "BoolProperty", "EffectRadius", "DoubleProperty", "TetheredDinos",
                 "ArrayProperty", "ObjectProperty", "RadiusSetting", "IntProperty"]
        ids = {name: struct.pack("<Q", i) for i, name in enumerate(names, 10)}
        header = b"\x10\0" + b"".join(ids[name][:4] + struct.pack("<I", len(name) + 1) + name.encode() + b"\0"
                                     for name in names)
        leash, far, near, other = [bytes([i]) * 16 for i in range(1, 5)]
        transforms = b"".join(struct.pack("<16s7d", actor, x, 0, 0, 0, 0, 0, 1)
                              for actor, x in [(leash, 0), (far, 30000), (near, 100), (other, 40000)]) + bytes(16)
        label = b"Structure_DinoLeash_C_123\0"
        value = ids[names[0]] + bytes(8) + struct.pack("<I", len(label)) + label + bytes(6)
        value += ids["Activated"] + ids["BoolProperty"] + bytes(8) + b"\x10"
        value += ids["EffectRadius"] + ids["DoubleProperty"] + struct.pack("<IIBd", 0, 8, 0, 6000)
        value += ids["TetheredDinos"] + ids["ArrayProperty"] + struct.pack("<I", 1) + ids["ObjectProperty"]
        value += struct.pack("<IIBI", 0, 58, 0, 3) + b"\0\0" + far + b"\0\0" + near + b"\0\0" + other
        value += ids["RadiusSetting"] + ids["IntProperty"]
        mount = ids[names[1]] + bytes(12) + b"Qilin_Character_BP_C_2\0"
        rows = {leash: value, far: mount, near: mount, other: bytes(20) + b"Other_C_2\0"}
        db = sqlite3.connect(self.world)
        try:
            db.execute("CREATE TABLE custom(key TEXT, value BLOB)")
            db.executemany("INSERT INTO custom VALUES (?,?)", [("SaveHeader", header), ("ActorTransforms", transforms),
                                                              ("ActorTransformsDelta", bytes(16))])
            db.execute("CREATE TABLE game(key BLOB PRIMARY KEY, value BLOB)")
            db.executemany("INSERT INTO game VALUES (?,?)", rows.items())
            db.commit()
        finally:
            db.close()
        snapshot = self.auto()
        info = backup.manifest(snapshot)
        plan = backup.leash_preview(snapshot, info, "North_WP")
        self.assertEqual(plan.slots, ((leash, value.index(far), far),))
        with patch.object(backup, "game_is_running", return_value=False):
            backup.restore_snapshot(self.saved, self.archive, snapshot, "North_WP")
            self.assertEqual(backup.digest(self.world), plan.world_hash)
            with self.assertRaises(ValueError):
                backup.restore_snapshot(self.saved, self.archive, snapshot, "North_WP", ["shared"], leash_repair=plan)
            stale = backup.LeashRepair(plan.world_hash, ((leash, value.index(near), near),))
            with self.assertRaises(ValueError):
                backup.restore_snapshot(self.saved, self.archive, snapshot, "North_WP", leash_repair=stale)
            self.assertEqual(backup.digest(self.world), plan.world_hash)
            rescue = backup.restore_snapshot(self.saved, self.archive, snapshot, "North_WP", leash_repair=plan)
        self.assertEqual(backup.digest(rescue / "Saved" / self.world.relative_to(self.saved)), plan.world_hash)
        self.assertEqual(backup.validate(snapshot), info)
        rows[leash] = value.replace(far, bytes(16))
        db = sqlite3.connect(self.world)
        try:
            self.assertEqual(dict(db.execute("SELECT * FROM game")), rows)
            self.assertEqual(backup.leash_slots(db), ())
        finally:
            db.close()

    def test_retention(self):
        self.world.unlink()
        self.write_world("first")
        first = self.auto()
        manual = backup.backup_with_retry(self.saved, self.archive, "manual")
        self.write_world("second")
        second = self.auto()
        self.assertTrue(first.exists())
        backup.save_policy(self.archive, backup.Retention(mode="count", count=1))
        self.assertTrue(first.exists())
        self.write_world("third")
        third = self.auto()
        self.assertEqual(set(backup.snapshots(self.archive)), {manual, third})
        self.assertFalse(second.exists())
        self.assertEqual((third / "Saved/SaveGames/example.sav").read_bytes(), b"shared")


    def first(self):
        self.world.unlink()
        self.write_world("north")
        return self.auto()

    def restore(self, snap, scopes=None):
        with patch.object(backup, "game_is_running", return_value=False):
            return backup.restore_snapshot(self.saved, self.archive, snap, "North_WP", scopes)

    def test_incomplete_manifest(self):
        snap = self.first()
        data = backup.manifest(snap)
        del data["files"][self.world.relative_to(self.saved).as_posix()]
        backup.write_json(snap / "snapshot.json", data)
        with self.assertRaises(ValueError):
            self.restore(snap)
        self.assertTrue(self.world.exists())
        self.assertTrue(backup.health(self.archive)[snap.name])
        (snap / "snapshot.json").write_text("{")
        self.write_world("after")
        with self.assertLogs(level="WARNING"):
            self.assertTrue(self.auto())

    def test_bad_world_cannot_prune(self):
        snap = self.first()
        backup.save_policy(self.archive, backup.Retention(mode="count", count=1))
        for bad in (b"", b"not a map", backup.SQLITE_MAGIC + b"broken" * 40):
            self.world.write_bytes(bad)
            with self.assertRaises((ValueError, sqlite3.Error)):
                self.auto()
            self.assertTrue(snap.exists())

    def test_broken_hardlink(self):
        snap = self.first()
        (snap / "Saved/SaveGames/example.sav").write_bytes(b"damaged")
        with self.assertLogs(level="ERROR"):
            repaired = self.auto()
        self.assertTrue(backup.validate(repaired))
        self.assertEqual((repaired / "Saved/SaveGames/example.sav").read_bytes(), b"shared")

    def test_preserve_unknown_mods_and_partial_restore(self):
        profile = self.world.parent / "LocalPlayer.arkprofile"
        profile.write_bytes(b"one")
        snap = self.first()
        profile.write_bytes(b"two")
        self.write_world("new")
        self.shared.write_bytes(b"changed")
        cfg = self.saved / backup.SETTINGS
        cfg.parent.mkdir(parents=True)
        cfg.write_bytes(b"[ServerSettings]\r\nActiveMods=22,55\r\n")
        before = backup.digest(self.world)
        self.restore(snap, ["profile"])
        self.assertEqual(before, backup.digest(self.world))
        self.assertEqual(profile.read_bytes(), b"one")
        self.assertEqual(self.shared.read_bytes(), b"changed")
        profile.write_bytes(b"three")
        self.restore(snap, ["world"])
        self.assertNotEqual(before, backup.digest(self.world))
        self.assertEqual(profile.read_bytes(), b"three")
        self.restore(snap, ["shared", "mods"])
        self.assertEqual(self.shared.read_bytes(), b"shared")
        self.assertEqual(backup.active_mods(self.saved), ["22", "55"])

    def test_mods_only(self):
        cfg = self.saved / backup.SETTINGS
        cfg.parent.mkdir(parents=True)
        cfg.write_bytes(b"[ServerSettings]\r\nActiveMods=11,22\r\n")
        snap = self.first()
        cfg.write_bytes(b"[ServerSettings]\r\nActiveMods=33,11\r\nOther=1\r\n")
        self.shared.write_bytes(b"changed")
        self.restore(snap, ["mods"])
        self.assertEqual(backup.active_mods(self.saved), ["11","22"])
        self.assertIn(b"Other=1", cfg.read_bytes())
        self.assertEqual(self.shared.read_bytes(), b"changed")

    def test_pin_and_disk(self):
        snap = self.first()
        self.assertTrue(backup.toggle_pin(self.archive, snap))
        backup.save_policy(self.archive, backup.Retention(mode="count", count=1))
        self.write_world("new")
        second = self.auto()
        self.assertTrue(snap.exists())
        self.assertTrue(backup.validate(snap))
        self.assertFalse(backup.toggle_pin(self.archive, snap))
        backup.save_policy(self.archive, backup.Retention(min_free_gib=5))
        self.write_world("disk")
        with patch.object(backup.shutil, "disk_usage") as disk:
            disk.return_value.free = 2**30
            with self.assertRaises(OSError):
                self.auto()
        self.assertEqual(len(backup.snapshots(self.archive)), 2)
        entries = [(p, backup.manifest(p)) for p in (snap, second)]
        policy = backup.Retention(limit_gib=1)
        sizes = [(2, 2**30, [snap, second]), (1, 100, [snap])]
        self.assertEqual(backup.retention_plan(entries, policy, time.time(), sizes=sizes), [snap])

    def test_delayed_shared_and_exit(self):
        self.first()
        os.utime(self.world, (time.time()-660,)*2)
        self.shared.write_bytes(b"changed")
        last = backup.backup_with_retry(self.saved, self.archive, "exit")
        self.assertTrue(backup.validate(last))
        self.assertIsNone(self.auto())

    def test_custom_locations_and_legacy_policy(self):
        runtime = backup.runtime
        game = self.saved.parent / "new game"
        exe = game / runtime.GAME
        exe.parent.mkdir(parents=True)
        exe.touch()
        saved = game / "ShooterGame/Saved"
        saved.mkdir()
        with patch.object(runtime, "CONFIG", self.saved.parent / "locations.json"):
            with self.assertRaises(ValueError):
                runtime.configure(game, saved / "Auto Backups")
            runtime.configure(game, self.archive)
            self.assertEqual(runtime.locations(), (saved, self.archive))
        policy = dict(mode="tiered", count=5, days=4, full_hours=2, hourly_hours=24, daily_days=7, rescue=0)
        backup.write_json(self.archive / backup.POLICY_FILE, policy)
        self.assertEqual(backup.load_policy(self.archive), backup.Retention(**policy))

    def test_marker_and_timestamp_tie(self):
        instant = time.time_ns()
        for path in self.worlds.values():
            os.utime(path, ns=(instant, instant))
        self.assertIsNone(self.auto())
        (self.saved / "ARKSaveManager.map").write_text("North_WP\nplaying\n")
        self.assertEqual(backup.detected_map(self.saved), ("North_WP", True))

    def test_notification(self):
        with patch.object(backup,"BACKUP_DIR",self.archive), patch.object(backup,"ARCHIVE",self.archive), \
             patch.object(backup,"backup_with_retry",side_effect=OSError("test")), \
             patch.object(backup.runtime,"notify") as notify, patch.object(backup.logging,"exception"):
            self.assertEqual(backup.run_auto(), 1)
            self.assertEqual(backup.run_auto(), 1)
            notify.assert_called_once()

if __name__ == "__main__":
    unittest.main()
