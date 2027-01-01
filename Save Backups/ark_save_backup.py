import argparse
import contextlib
import csv
import hashlib
import json
import logging
import math
import msvcrt
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path


import ark_runtime as runtime

BACKUP_DIR = runtime.HOME
SAVED, ARCHIVE = runtime.locations()
FOLDERS = ("SavedArksLocal", "LocalProfiles", "SaveGames")
MAP_ROOT, *SHARED_FOLDERS = FOLDERS
SETTINGS = Path("Config/Windows/GameUserSettings.ini")
ACTIVE_MODS = re.compile(rb"^([ \t]*ActiveMods[ \t]*=[ \t]*)([^\r\n]*)", re.I | re.M)
LAST_PLAYED = re.compile(rb"^[ \t]*LastMapPlayed[ \t]*=[ \t]*([^\r\n]+)", re.I | re.M)
SIDECARS = ("-wal", "-journal", "-shm")
PENDING = ".ark-restore-in-progress"
SQLITE_MAGIC = b"SQLite format 3\x00"
SNAPSHOT_LABELS = {"auto": "自动", "manual": "手动", "before-restore": "回档前"}
MAP_LABELS = {"LostColony": "Lost Colony", "TheIsland": "The Island"}


def timestamp():
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    with path.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


@contextlib.contextmanager
def archive_lock(archive):
    with (archive / ".lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def map_folder(name):
    if not isinstance(name, str) or not re.fullmatch(r"[\w -]+", name):
        raise ValueError("地图名称无效")
    return f"{MAP_ROOT}/{name}"


def map_label(name):
    short = name.removesuffix("_WP")
    return MAP_LABELS.get(short, short.replace("_", " "))


def snapshot_maps(info):
    if "map" in info:
        return [info["map"]]
    return sorted({Path(name).parts[1] for name in info["files"]
                   if name.startswith(f"{MAP_ROOT}/") and Path(name).suffix.lower() == ".ark"})


def files_for_map(files, name):
    prefixes = tuple(f"{folder}/" for folder in (map_folder(name), *SHARED_FOLDERS))
    return {relative: value for relative, value in files.items() if relative.startswith(prefixes)}


def world_file(info, name):
    prefix = map_folder(name) + "/"
    primary = prefix + name + ".ark"
    if primary in info["files"]:
        return primary
    worlds = [key for key in info["files"] if key.startswith(prefix) and key.endswith(".ark")]
    return worlds[0] if len(worlds) == 1 else None


def world_write_time(info, name):
    # The backup may include newer profile data while reusing an older map.
    key = world_file(info, name)
    if not key:
        return "未知"
    try:
        source = info["source"]
        stamps = [source[key][1]]
        wal = source.get(key + "-wal")
        if wal and wal[0] > 32:
            stamps.append(wal[1])
        if any(type(stamp) is not int or stamp <= 0 for stamp in stamps):
            return "未知"
        return datetime.fromtimestamp(max(stamps) // 1_000_000_000).strftime("%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, IndexError, OverflowError, OSError, ValueError):
        return "未知"


def riding_notice(snapshot, info, name):
    """Read only the mounted-player references recognized in ASA v16 saves."""
    key = world_file(info, name)
    if not key or key + "-wal" in info["files"] or key + "-journal" in info["files"]:
        return ""
    try:
        path = snapshot / "Saved" / check_path(key)
        if not path.resolve().is_relative_to(snapshot.resolve()):
            return ""
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            row = db.execute("SELECT value FROM custom WHERE key='SaveHeader' AND length(value)<=67108864").fetchone()
            if not row or not isinstance(row[0], bytes) or not row[0].startswith(b"\x10\0"):
                return ""
            header = row[0]
            # Each name table entry has a four-byte identifier and a string length.
            fields = []
            for field in (b"SavedRidingDino\0", b"ObjectProperty\0"):
                offset = header.find(len(field).to_bytes(4, "little") + field)
                if offset < 4:
                    return ""
                fields.append(header[offset - 4:offset] + bytes(4))
            # ObjectProperty with a local 16-byte actor key and a two-byte type tag.
            reference = b"".join(fields) + bytes(4) + (18).to_bytes(4, "little") + bytes(3)
            # ASA stores the actor name at byte 20, after the fixed header and name length.
            players = db.execute("SELECT substr(value, instr(value, ?)+?, 16) FROM game "
                                 "WHERE substr(value, 21, 15)=? AND instr(value, ?)>0",
                                 (reference, len(reference), b"PlayerPawnTest_", reference))
            mounted = 0
            for (actor,) in players:
                if not isinstance(actor, bytes) or len(actor) != 16:
                    continue
                creature = db.execute("SELECT substr(value, 21, 21) FROM game WHERE key=?", (actor,)).fetchone()
                if creature == (b"Qilin_Character_BP_C_",):
                    mounted += 1
            if mounted:
                return f"存盘时有 {mounted} 名角色骑着麒麟。"
    except (OSError, ValueError, sqlite3.Error):
        # Unsupported saves still go through normal restore validation.
        pass
    return ""


@dataclass(frozen=True)
class LeashRepair:
    world_hash: str
    # Each entry identifies a leash, the byte offset of a local reference and its actor.
    slots: tuple[tuple[bytes, int, bytes], ...]

    @property
    def count(self):
        return len({actor for _, _, actor in self.slots})


def leash_slots(db):
    """Identify stale references only in the known ASA v16 local-object layout."""
    data = dict(db.execute("SELECT key, value FROM custom WHERE key IN "
                           "('SaveHeader','ActorTransforms','ActorTransformsDelta') AND length(value)<=67108864"))
    header = data.get("SaveHeader")
    transforms = data.get("ActorTransforms")
    if not isinstance(header, bytes) or not header.startswith(b"\x10\0"):
        return ()
    if (not isinstance(transforms, bytes) or len(transforms) % 72 != 16
            or not transforms.endswith(bytes(16)) or data.get("ActorTransformsDelta") != bytes(16)):
        return ()

    def name_id(name):
        text = name.encode("ascii") + b"\0"
        token = struct.pack("<I", len(text)) + text
        index = header.find(token)
        if index < 4 or header.find(token, index + 1) != -1:
            raise ValueError("无法唯一识别拴绳存档字段")
        return header[index - 4:index] + bytes(4)

    leash_class = name_id("/Game/Extinction/Structures/DinoLeash/Structure_DinoLeash.Structure_DinoLeash_C")
    qilin_class = name_id("/Game/Dragontopia/Dragons/Qilin/Qilin_Character_BP.Qilin_Character_BP_C")
    active = name_id("Activated") + name_id("BoolProperty") + bytes(8) + b"\x10"
    radius_tag = name_id("EffectRadius") + name_id("DoubleProperty") + struct.pack("<IIB", 0, 8, 0)
    array_tag = (name_id("TetheredDinos") + name_id("ArrayProperty") + struct.pack("<I", 1)
                 + name_id("ObjectProperty") + bytes(4))
    after_array = name_id("RadiusSetting") + name_id("IntProperty")
    actors = db.execute("SELECT key,value FROM game WHERE substr(value,1,8) IN (?,?) ORDER BY key",
                        (leash_class, qilin_class))
    leashes = {}
    mounts = set()
    for key, value in actors:
        if not isinstance(key, bytes) or len(key) != 16 or key == bytes(16) or not isinstance(value, bytes):
            continue
        if value.startswith(leash_class) and value.startswith(b"Structure_DinoLeash_C_", 20):
            leashes[key] = value
        if value.startswith(qilin_class) and value.startswith(b"Qilin_Character_BP_C_", 20):
            mounts.add(key)
    if not leashes or not mounts:
        return ()
    positions = {}
    for offset in range(0, len(transforms) - 16, 72):
        key = transforms[offset:offset + 16]
        if key in leashes or key in mounts:
            xy = struct.unpack_from("<2d", transforms, offset + 16)
            if key in positions or not all(math.isfinite(x) for x in xy):
                return ()
            positions[key] = xy

    slots = []
    for key, value in leashes.items():
        if key not in positions:
            continue
        start = 20 + int.from_bytes(value[16:20], "little") + 6
        if not value.startswith(active + radius_tag, start):
            continue
        radius_start = start + len(active) + len(radius_tag)
        array_start = radius_start + 8
        if not value.startswith(array_tag, array_start):
            continue
        radius = struct.unpack_from("<d", value, radius_start)[0]
        size_start = array_start + len(array_tag)
        if not math.isfinite(radius) or radius <= 0 or len(value) < size_start + 9:
            continue
        size, flags, count = struct.unpack_from("<IBI", value, size_start)
        first = size_start + 9
        end = first + count * 18
        if flags or size != 4 + count * 18 or not value.startswith(after_array, end):
            continue
        # Local object slots are a two-byte tag followed by a 16-byte actor key.
        if any(value[i:i + 2] != bytes(2) for i in range(first, end, 18)):
            continue
        for i in range(first, end, 18):
            actor = value[i + 2:i + 18]
            if actor in mounts and actor in positions and math.dist(positions[key], positions[actor]) > 2 * radius:
                slots.append((key, i + 2, actor))
    return tuple(slots)


def leash_preview(snapshot, info, name):
    key = world_file(info, name)
    if not key or any(key + suffix in info["files"] for suffix in SIDECARS):
        return None
    try:
        path = snapshot / "Saved" / check_path(key)
        if not path.resolve().is_relative_to(snapshot.resolve()):
            return None
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
            slots = leash_slots(db)
        return LeashRepair(info["files"][key], slots) if slots else None
    except (OSError, ValueError, sqlite3.Error):
        return None


def repair_staged_leashes(path, repair):
    # Only the verified copy in the restore transaction is writable here.
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger'").fetchone():
            raise ValueError("地图数据库结构异常，已取消拴绳修复")
        db.execute("PRAGMA journal_mode=DELETE")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not repair.slots or leash_slots(db) != repair.slots:
                raise ValueError("拴绳记录已变化，请重新选择快照")
            updates = {}
            for key, offset, actor in repair.slots:
                if key not in updates:
                    original = db.execute("SELECT value FROM game WHERE key=?", (key,)).fetchone()[0]
                    updates[key] = bytearray(original)
                value = updates[key]
                if value[offset:offset + 16] != actor:
                    raise ValueError("拴绳对象不匹配，已取消回档")
                # Empty slots in the original array use an all-zero local actor key.
                value[offset:offset + 16] = bytes(16)
            for key, value in updates.items():
                if db.execute("UPDATE game SET value=? WHERE key=?", (value, key)).rowcount != 1:
                    raise ValueError("拴绳修复写入失败")
            if leash_slots(db):
                raise ValueError("拴绳修复复查失败")
    check_world(path)


def marker(saved):
    try:
        path = saved / "ARKSaveManager.map"
        name, state = path.read_text(encoding="utf8").splitlines()
        map_folder(name)
        return name, state == "playing" and 0 <= time.time() - path.stat().st_mtime <= 20
    except (ValueError, OSError):
        return None, False


def world_times(saved):
    root = saved / MAP_ROOT
    times = {}
    if root.is_dir() and not root.is_symlink() and not root.is_junction():
        for folder in root.iterdir():
            if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
                continue
            for world in folder.glob("*.ark"):
                for suffix in ("", "-wal", "-journal"):
                    path = world.with_name(world.name + suffix)
                    try:
                        if not path.is_symlink():
                            stamp = path.stat().st_mtime_ns
                            times[folder.name] = max(stamp, times.get(folder.name, 0))
                    except FileNotFoundError:
                        pass
    return times


def detected_map(saved):
    name, active = marker(saved)
    if active:
        return name, True
    times = world_times(saved)
    if not times:
        return None, False
    newest = max(times.values())
    choices = [n for n, t in times.items() if t == newest]
    recent = 0 <= time.time() - newest / 1e9 <= 600
    if len(choices) == 1 and recent:
        return choices[0], True
    return None, False


def last_configured_map(saved):
    settings = saved / SETTINGS
    if not settings.is_file():
        return None
    match = LAST_PLAYED.search(settings.read_bytes())
    if not match:
        return None
    name = match[1].strip().decode("utf-8")
    return name if (saved / map_folder(name)).is_dir() else None


def backup_map(saved, kind, archive=None):
    name, active = detected_map(saved)
    if active:
        return name
    known = last_configured_map(saved)
    if kind == "manual":
        return None if game_is_running() else known
    # Continue following the last unambiguous save for delayed mod/profile writes.
    times = world_times(saved)
    if not times:
        return None
    latest = max(times.values())
    choices = [n for n, t in times.items() if t == latest]
    if len(choices) != 1:
        return None
    candidate = choices[0]
    if known and known != candidate:
        return None
    if archive and (archive / "last-world.json").is_file():
        try:
            last = read_json(archive / "last-world.json")
            if last["name"] == candidate or latest > last["stamp"]:
                return candidate
        except (KeyError, ValueError, TypeError, OSError):
            pass
    if kind == "exit" and candidate == known:
        return candidate
    return None


def scan(root, map_name, raw=False):
    files = {}
    for name in (map_folder(map_name), *SHARED_FOLDERS):
        folder = root / name
        if folder.is_symlink() or folder.is_junction() or not folder.resolve().is_relative_to(root.resolve()):
            raise RuntimeError(f"无法读取重定向的存档目录 {folder}")
        for path in folder.rglob("*"):
            if path.is_symlink() or path.is_junction():
                raise RuntimeError(f"无法备份重定向的路径 {path}")
            if not path.is_file() or (not raw and path.name.endswith((".tmp", "-shm"))):
                continue
            stat = path.stat()
            files[path.relative_to(root).as_posix()] = [stat.st_size, stat.st_mtime_ns, stat.st_ino]
    return files


def active_mods(saved):
    config = saved / SETTINGS
    if not config.exists():
        return None
    match = ACTIVE_MODS.search(config.read_bytes())
    if not match:
        return None
    if not match[2].strip():
        return []
    values = [piece.strip() for piece in match[2].split(b",") if piece.strip()]
    if not all(piece.isdigit() for piece in values):
        raise ValueError("无法读取游戏配置中的 ActiveMods")
    return [piece.decode("ascii") for piece in values]


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_save(source, target, raw=False):
    with source.open("rb") as stream:
        is_db = stream.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    if raw or not is_db:
        shutil.copy2(source, target)
        return

    deadline = time.monotonic() + 30

    def check_deadline(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError(f"存档正在写入 {source.name}")

    with contextlib.closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as live:
        with contextlib.closing(sqlite3.connect(target)) as copy:
            live.backup(copy, pages=256, sleep=0.1, progress=check_deadline)
            copy.execute("PRAGMA journal_mode=DELETE").fetchone()
            if copy.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError(f"数据库校验失败 {source.name}")
    shutil.copystat(source, target)


def snapshots(archive):
    return sorted((p for p in archive.glob("[0-9]*") if (p / "snapshot.json").is_file()), reverse=True)


POLICY_FILE = "retention.json"
MODES = {"all": "全部保留", "count": "按份数", "days": "按天数", "tiered": "分时段"}


@dataclass(frozen=True)
class Retention:
    mode: str = "all"
    count: int = 24
    days: int = 7
    full_hours: int = 2
    hourly_hours: int = 24
    daily_days: int = 7
    rescue: int = 0
    min_free_gib: int = 0
    limit_gib: int = 0

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError("未知的保留策略")
        for key, value in asdict(self).items():
            if key != "mode" and (type(value) is not int or not (0 if key in ("rescue", "min_free_gib", "limit_gib") else 1) <= value <= 9999):
                raise ValueError("保留数量和时间须为 1 到 9999 的整数")
        if not self.full_hours < self.hourly_hours < self.daily_days * 24:
            raise ValueError("每小时保留的截止时间须晚于全部保留，且早于按天保留的截止时间")

    @property
    def enabled(self):
        return self.mode != "all" or self.rescue > 0 or self.limit_gib > 0

    def description(self):
        return {"all": "自动备份全部保留", "count": f"自动备份保留最近 {self.count} 份",
                "days": f"自动备份保留最近 {self.days} 天",
                "tiered": f"最近 {self.full_hours} 小时全留，至 {self.hourly_hours} 小时每小时留一份，至 {self.daily_days} 天每天留一份"}[self.mode]


def load_policy(archive):
    try:
        data = read_json(archive / POLICY_FILE)
    except FileNotFoundError:
        return Retention()
    if not isinstance(data, dict) or not (asdict(Retention()).keys() - {"limit_gib", "min_free_gib"}) <= data.keys() <= asdict(Retention()).keys():
        raise ValueError("保留策略文件不完整")
    return Retention(**data)


def save_policy(archive, policy):
    with archive_lock(archive):
        with tempfile.NamedTemporaryFile(dir=archive, delete=False) as stream:
            temp = Path(stream.name)
        try:
            write_json(temp, asdict(policy))
            temp.replace(archive / POLICY_FILE)
        finally:
            temp.unlink(missing_ok=True)


def pinned(path):
    return (path / ".pinned").exists()


def toggle_pin(archive, path):
    with archive_lock(archive):
        if path not in snapshots(archive) or path.is_junction() or path.is_symlink():
            raise ValueError("快照不存在或路径异常")
        flag = path / ".pinned"
        if pinned(path):
            flag.unlink()
            return False
        flag.touch(exist_ok=False)
        return True


def measure(paths):
    records = {}
    for path in paths:
        for item in path.rglob("*"):
            if item.is_file() and not item.is_symlink():
                stat = item.stat()
                row = records.setdefault((stat.st_dev, stat.st_ino), (stat.st_nlink, stat.st_size, []))
                row[2].append(path)
    return list(records.values())


def retention_plan(entries, policy, now, only_map=None, sizes=None):
    entries = dict(entries)
    candidates = []
    locked = {p for p in entries if pinned(p)}

    # Preview and execution share this planner. Old collections have no single map.
    groups = {}
    for path, info in entries.items():
        match = re.fullmatch(r"\d{8}-\d{6}-\d{6}-(auto|before-restore)", path.name)
        name = info.get("map")
        if not match or not name or (only_map and name != only_map):
            continue
        kind = match[1]
        if info.get("raw") is not (kind == "before-restore"):
            continue
        created = datetime.fromisoformat(info["created"])
        if created.tzinfo is None:
            raise ValueError("无法确认备份时间")
        groups.setdefault((name, kind), []).append((created.timestamp(), path))

    remove = []
    for (_, kind), items in groups.items():
        items.sort(reverse=True)
        if items[0][0] > now:
            continue  # Clock moved backwards.
        if kind == "before-restore":
            if policy.rescue:
                remove.extend(path for _, path in items[policy.rescue:])
            continue
        seen = set()
        for i, (stamp, path) in enumerate(items):
            age_hours = (now - stamp) / 3600
            discard = False
            if policy.mode == "count":
                discard = i >= policy.count
            elif policy.mode == "days":
                discard = age_hours >= policy.days * 24
            elif policy.mode == "tiered" and age_hours >= policy.full_hours:
                local = datetime.fromtimestamp(stamp)
                bucket = ("hour", local.date(), local.hour) if age_hours < policy.hourly_hours else ("day", local.date())
                discard = age_hours >= policy.daily_days * 24 or bucket in seen
                seen.add(bucket)
            if i and discard:
                remove.append(path)
            if i and path not in locked:
                candidates.append((stamp, path))
    remove = set(remove) - locked
    if policy.limit_gib:
        sizes = measure(entries) if sizes is None else sizes
        total = sum(size for _, size, _ in sizes)
        by_path = {}
        for links, size, paths in sizes:
            if links == len(paths):
                ref = [links, size]
                for p in paths:
                    by_path.setdefault(p, []).append(ref)

        def release(p):
            nonlocal total
            for ref in by_path.get(p, ()):
                ref[0] -= 1
                if not ref[0]:
                    total -= ref[1]

        for p in remove:
            release(p)
        for _, p in sorted(candidates):
            if total <= policy.limit_gib * 2**30:
                break
            if p not in remove:
                remove.add(p)
                release(p)
    return sorted(remove, reverse=True)


def checked_files(path, info):
    # Never remove a folder with extra files, redirects or data from another map.
    if path.is_symlink() or path.is_junction() or path.resolve() != path.parent.resolve() / path.name:
        raise ValueError(f"跳过重定向目录 {path.name}")
    files = info["files"]
    prefix = map_folder(info["map"]) + "/"
    if files_for_map(files, info["map"]) != files or not any(
            key.startswith(prefix) and key.endswith(".ark") for key in files):
        raise ValueError(f"快照范围异常 {path.name}")
    expected = {path / "Saved" / check_path(key): value for key, value in files.items()}
    actual = set()
    for item in path.rglob("*"):
        if item.is_symlink() or item.is_junction():
            raise ValueError(f"跳过重定向文件 {path.name}")
        if item.is_file():
            actual.add(item)
    actual.discard(path / ".pinned")
    if actual != set(expected) | {path / "snapshot.json"}:
        raise ValueError(f"快照文件清单不一致 {path.name}")
    return expected


def prune_after_auto(archive, latest, name):
    # Called inside archive_lock only after a new automatic snapshot is published.
    policy = load_policy(archive)
    if not policy.enabled:
        return
    if archive.is_symlink() or archive.is_junction():
        raise ValueError("备份目录已重定向，取消清理")
    entries = {}
    for p in snapshots(archive):
        try:
            entries[p] = manifest(p)
        except Exception:
            logging.warning("发现异常清单，暂停本次清理 %s", p.name)
            return
    plan = [p for p in retention_plan(entries.items(), policy, time.time())
            if entries[p].get("map") == name]
    if not plan:
        return
    info = entries[latest]
    if latest in plan or info["map"] != name or info["raw"] or not latest.name.endswith("-auto"):
        raise ValueError("最新自动备份异常，取消清理")
    if info.get("mods") is None and any(entries[p].get("mods") for p in plan):
        logging.warning("未确认 Mod 配置，暂停本次清理")
        return
    for item, checksum in checked_files(latest, info).items():
        if digest(item) != checksum:
            raise ValueError(f"新备份校验失败，取消清理 {item.name}")
    for path in plan:
        try:
            if pinned(path):
                continue
            checked_files(path, entries[path])
            shutil.rmtree(path)
            logging.info("按保留策略清理 %s %s", name, path.name)
        except (ValueError, OSError) as error:
            logging.warning("跳过清理 %s：%s", path.name, error)


def manifest(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError("快照目录已重定向")
    info = read_json(path / "snapshot.json")
    if not isinstance(info, dict) or not isinstance(info.get("files"), dict) or not isinstance(info.get("source"), dict):
        raise ValueError("快照清单不完整")
    if type(info.get("raw")) is not bool or not isinstance(info.get("created"), str):
        raise ValueError("快照属性缺失")
    datetime.fromisoformat(info["created"])
    mods = info.get("mods")
    if mods is not None and (not isinstance(mods, list) or not all(isinstance(m, str) and m.isdigit() for m in mods)):
        raise ValueError("Mod 清单无效")
    info["mods"] = None if not mods and not info.get("mods_known") else mods
    expected = {k for k in info["source"] if info["raw"] or not k.endswith(SIDECARS)}
    if set(info["files"]) != expected:
        raise ValueError("快照文件与来源清单不一致")
    for key, checksum in info["files"].items():
        check_path(key)
        if not isinstance(checksum, str) or not re.fullmatch("[0-9a-f]{64}", checksum):
            raise ValueError("校验值缺失")
    names = snapshot_maps(info)
    if not names:
        raise ValueError("快照没有地图")
    for name in names:
        prefix = map_folder(name) + "/"
        if not any(key.startswith(prefix) and key.endswith(".ark") for key in expected):
            raise ValueError("快照缺少地图文件")
    if "map" in info and files_for_map(info["files"], info["map"]) != info["files"]:
        raise ValueError("快照混入其他地图")
    return info


def check_world(file):
    with file.open("rb") as f:
        if f.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
            raise ValueError(f"地图为空或不是受支持的 SQLite 存档：{file.name}")
    uri = file.resolve().as_uri() + "?mode=ro&immutable=1"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError(f"地图数据库损坏：{file.name}")
        if not conn.execute("SELECT 1 FROM game LIMIT 1").fetchone():
            raise ValueError(f"地图没有游戏记录：{file.name}")


def identities(path, files):
    stats = {}
    for key in files:
        try:
            s = (path / "Saved" / check_path(key)).stat()
        except OSError:
            return {}
        stats[key] = [s.st_ino, s.st_size, s.st_mtime_ns]
    return stats


def validate(path, cache=None):
    info = manifest(path)
    cache = {} if cache is None else cache
    for key, expected in info["files"].items():
        item = path / "Saved" / check_path(key)
        if not item.resolve().is_relative_to(path.resolve()):
            raise ValueError("快照路径已重定向")
        s = item.stat()
        inode = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, key.endswith(".ark"))
        if inode not in cache:
            if key.endswith(".ark"):
                check_world(item)
            cache[inode] = digest(item)
        if cache[inode] != expected:
            raise ValueError(f"哈希不匹配：{key}")
    return info


def health(archive):
    results, cache = {}, {}
    with archive_lock(archive):
        for path in sorted(archive.glob("[0-9]*"), reverse=True):
            if path.is_dir():
                try:
                    validate(path, cache)
                    results[path.name] = ""
                except Exception as error:
                    results[path.name] = str(error)
    return results


def ensure_space(folder, required, policy):
    available = shutil.disk_usage(folder).free
    if available < required + policy.min_free_gib * 2**30:
        raise OSError(f"{folder.drive} 空间不足，需 {required / 2**20:.0f} MiB 并预留 {policy.min_free_gib} GiB")


def limits(archive):
    try:
        return load_policy(archive)
    except (TypeError, ValueError, OSError):
        logging.exception("策略不可读，本次只备份不清理")
        return Retention()


def latest_regular(archive, map_name):
    for path in snapshots(archive):
        try:
            info = manifest(path)
            if not info["raw"] and map_name in snapshot_maps(info):
                return path, info
        except (ValueError, KeyError, TypeError, OSError, AttributeError):
            logging.warning("跳过无效快照 %s", path.name)
    return None, {"source": {}, "files": {}, "mods": []}


def signature(source, name):
    return [source.get(name + suffix) for suffix in ("", *SIDECARS)]


def make_backup(saved, archive, kind, map_name, raw=False):
    if (saved / PENDING).exists():
        raise RuntimeError("有未完成的回档。退出游戏后打开存档管理脚本以恢复现场。")
    source = scan(saved, map_name, raw)
    mods = active_mods(saved)
    if not raw and not source:
        raise RuntimeError("存档目录为空")
    if not raw and not any(name.startswith(f"{map_folder(map_name)}/") and name.endswith(".ark") for name in source):
        raise RuntimeError(f"地图 {map_label(map_name)} 还没有写入磁盘的存档")
    policy = limits(archive)
    previous, old = latest_regular(archive, map_name)
    if (kind == "auto" and old.get("map") == map_name and source == old["source"]
            and mods == old["mods"] and previous):
        # Skip unchanged content only if the last verified file identity still matches.
        saved_stats = old.get("verified", {})
        if saved_stats and saved_stats == identities(previous, old["files"]):
            return None
    if previous and not raw:
        try:
            validate(previous)
        except Exception:
            logging.exception("旧快照损坏，改为从游戏完整复制")
            previous = None
            old = {"source": {}, "files": {}, "mods": []}
    if (kind == "auto" and previous and old.get("map") == map_name and source == old["source"]
            and mods == old["mods"]):
        return None
    if not raw:
        for key in source:
            if key.endswith(".ark"):
                with (saved / key).open("rb") as stream:
                    if stream.read(len(SQLITE_MAGIC)) != SQLITE_MAGIC:
                        raise ValueError("地图为空或格式异常，已停止备份")


    required = sum(value[0] for key, value in source.items()
                   if raw or not previous or signature(source, key) != signature(old["source"], key))
    ensure_space(archive, required, policy)
    stage = Path(tempfile.mkdtemp(prefix=".backup-", dir=archive))
    try:
        records = {}
        for name in source:
            if not raw and name.endswith(SIDECARS):
                continue
            target = stage / "Saved" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            old_hash = old["files"].get(name)
            if not raw and previous and old_hash and signature(source, name) == signature(old["source"], name):
                original = previous / "Saved" / name
                try:
                    os.link(original, target)
                except OSError:
                    shutil.copy2(original, target)
                records[name] = old_hash
            else:
                copy_save(saved / name, target, raw)
                records[name] = digest(target)

        if scan(saved, map_name, raw) != source or active_mods(saved) != mods:
            raise BlockingIOError("游戏在备份期间写入，正在等待存档稳定")
        active_map, is_active = detected_map(saved)
        if not raw and is_active and active_map != map_name:
            raise BlockingIOError("地图已切换，正在重新检查")
        name = f"{timestamp()}-{kind}"
        info = {"created": datetime.now().astimezone().isoformat(timespec="seconds"),
                "map": map_name, "raw": raw, "mods": mods, "mods_known": mods is not None,
                "source": source, "files": records}
        info["verified"] = identities(stage, records)
        write_json(stage / "snapshot.json", info)
        if not raw:
            validate(stage)
        elif any(digest(stage / "Saved" / k) != h for k, h in records.items()):
            raise ValueError("回档前备份校验失败")
        ensure_space(archive, 0, policy)
        return stage.rename(archive / name)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def backup_with_retry(saved, archive, kind):
    with archive_lock(archive):
        for attempt in range(3):
            try:
                name = backup_map(saved, kind, archive)
                if not name:
                    if kind in ("auto", "exit"):
                        return None
                    raise RuntimeError("暂时无法识别唯一的地图。请等待游戏写入地图存档，或退出游戏后再试。")
                effective_kind = "auto" if kind == "exit" else kind
                path = make_backup(saved, archive, effective_kind, name)
                times = world_times(saved)
                if name in times:
                    runtime.atomic(archive / "last-world.json", {"name": name, "stamp": times[name]})
                if path:
                    logging.info("备份完成 %s %s", name, path.name)
                    if effective_kind == "auto":
                        try:
                            prune_after_auto(archive, path, name)
                        except Exception:
                            logging.exception("备份已完成，清理中止")
                return path
            except (BlockingIOError, FileNotFoundError, PermissionError, TimeoutError, sqlite3.OperationalError):
                if attempt == 2:
                    raise
                time.sleep(2)


def game_is_running():
    result = subprocess.run(["tasklist.exe", "/FO", "CSV", "/NH"], check=True,
                            capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    names = {row[0].lower() for row in csv.reader(result.stdout.decode("ascii", errors="replace").splitlines()) if row}
    return bool(names & {"arkascended.exe", "arkascended_be.exe", "arkascendedserver.exe"})


def require_game_closed():
    if game_is_running():
        raise RuntimeError("请先正常退出方舟，再回档。游戏退出时可能会写入存档。")


def check_path(name):
    path = Path(name)
    if (path.anchor or len(path.parts) < 2 or path.parts[0] not in FOLDERS or ".." in path.parts
            or ":" in name or "\\" in name or path.as_posix() != name):
        raise ValueError("快照包含无效的存档路径")
    return path


def recover_restore(saved):
    pending = saved / PENDING
    if not pending.exists():
        return
    require_game_closed()
    targets = read_json(pending / "moves.json")
    for name, existed in reversed(targets):
        if name not in (*FOLDERS, SETTINGS.as_posix()):
            parent, _, map_name = name.partition("/")
            if parent != MAP_ROOT or map_folder(map_name) != name:
                raise ValueError("未完成的回档包含无效路径")
        live = saved / name
        old = pending / "previous" / name
        if live.exists() and (old.exists() or not existed):
            discarded = pending / "discarded" / name
            discarded.parent.mkdir(parents=True, exist_ok=True)
            live.rename(discarded)
        if old.exists():
            old.rename(live)
    shutil.rmtree(pending)
    logging.info("已撤销未完成的回档")


SCOPES = ("world", "profile", "shared", "mods")


def is_player_file(relative):
    return ".arkprofile" in relative.name.lower()


def restore_snapshot(saved, archive, snapshot, map_name, scopes=None, *, leash_repair=None):
    scopes = set(SCOPES if scopes is None else scopes)
    if not scopes or not scopes.issubset(SCOPES):
        raise ValueError("请选择有效的回档范围")
    with archive_lock(archive):
        require_game_closed()
        recover_restore(saved)
        if snapshot not in snapshots(archive):
            raise ValueError("快照不在当前备份库")
        info = validate(snapshot)
        if map_name not in snapshot_maps(info):
            raise ValueError("这份备份没有所选地图")
        if leash_repair is not None:
            world_key = world_file(info, map_name)
            if ("world" not in scopes or not world_key or info["files"][world_key] != leash_repair.world_hash
                    or any(world_key + suffix in info["files"] for suffix in SIDECARS)):
                raise ValueError("拴绳修复与当前地图不匹配，请重新选择快照")
        map_target = map_folder(map_name)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=saved) as tmp:
            stage = Path(tmp) / "transaction"
            incoming = stage / "incoming"
            incoming.mkdir(parents=True)
            targets = []
            files = files_for_map(info["files"], map_name)
            current = scan(saved, map_name, raw=True)
            selected = set()
            if "world" in scopes or "profile" in scopes:
                prefix = map_target + "/"
                if "profile" in scopes and not any(
                    key.startswith(prefix) and is_player_file(Path(key)) for key in files
                ) and any(key.startswith(prefix) and is_player_file(Path(key)) for key in current):
                    raise ValueError("快照缺少独立角色文件，已停止。取消勾选角色即可保留现有角色文件。")
                partial = ("world" in scopes) != ("profile" in scopes)
                if partial and "world" not in scopes and not any(
                        n.startswith(prefix) and n.endswith(".ark") for n in current):
                    raise ValueError("当前地图不存在，无法单独恢复角色")
                targets.append(map_target)
                for name in files:
                    if name.startswith(prefix) and ("profile" if is_player_file(Path(name)) else "world") in scopes:
                        selected.add(name)
                if partial:
                    for name in current:
                        if name.startswith(prefix) and ("profile" if is_player_file(Path(name)) else "world") not in scopes:
                            target = incoming / check_path(name)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(saved / name, target)
            for scope, folder in (("profile", "LocalProfiles"), ("shared", "SaveGames")):
                if scope in scopes:
                    subset = {key for key in files if key.startswith(folder + "/")}
                    if subset:
                        targets.append(folder)
                        selected.update(subset)
            ensure_space(saved, sum((snapshot / "Saved" / key).stat().st_size for key in selected),
                         limits(archive) if saved.drive == archive.drive else Retention())
            for name in selected:
                checksum = files[name]
                relative = check_path(name)
                target = incoming / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / "Saved" / relative, target)
                if digest(target) != checksum:
                    raise RuntimeError(f"快照校验失败 {name}")

            if leash_repair is not None:
                repair_staged_leashes(incoming / check_path(world_key), leash_repair)

            if "mods" in scopes and info["mods"] is not None and active_mods(saved) != info["mods"]:
                mods = ",".join(info["mods"]).encode("ascii")
                if not re.fullmatch(rb"[0-9,]*", mods):
                    raise ValueError("快照里的 Mod 列表无效")
                live_cfg = saved / SETTINGS
                data = live_cfg.read_bytes() if live_cfg.exists() else b""
                data, replaced = ACTIVE_MODS.subn(lambda match: match[1] + mods, data)
                if not replaced:
                    header = re.search(rb"^(?:\xef\xbb\xbf)?\[ServerSettings\][ \t]*(?=\r?$)", data,
                                       flags=re.I | re.M)
                    line = b"\r\nActiveMods=" + mods
                    if header:
                        data = data[:header.end()] + line + data[header.end():]
                    else:
                        data += b"\r\n[ServerSettings]" + line + b"\r\n"
                (incoming / SETTINGS).parent.mkdir(parents=True, exist_ok=True)
                (incoming / SETTINGS).write_bytes(data)
                targets.append(SETTINGS.as_posix())

            if not targets:
                raise ValueError("没有可恢复的所选数据")
            if current != scan(saved, map_name, raw=True):
                raise RuntimeError("备份准备期间存档已变化，请重试")
            require_game_closed()
            rescue = make_backup(saved, archive, "before-restore", map_name, raw=True)
            require_game_closed()
            moves = [(name, (saved / name).exists()) for name in targets]
            write_json(stage / "moves.json", moves)
            pending = stage.rename(saved / PENDING)
            try:
                for name, existed in moves:
                    live = saved / name
                    previous = pending / "previous" / name
                    if existed:
                        previous.parent.mkdir(parents=True, exist_ok=True)
                        live.rename(previous)
                    replacement = pending / "incoming" / name
                    if replacement.exists():
                        live.parent.mkdir(parents=True, exist_ok=True)
                        replacement.rename(live)
                pending.rename(Path(tmp) / "completed")
            except BaseException:
                recover_restore(saved)
                raise
            logging.info("地图 %s 已回档到 %s；操作前已备份到 %s；范围 %s；快照地图写盘 %s；解除远程拴绳 %d 只",
                         map_name, snapshot.name, rescue.name, ",".join(sorted(scopes)), world_write_time(info, map_name),
                         leash_repair.count if leash_repair else 0)
            return rescue


def choose_snapshot(archive):
    choices = snapshots(archive)
    if not choices:
        print("还没有存档快照。")
        return None
    page = 0
    while True:
        for index, path in enumerate(choices[page:page + 15], page + 1):
            info = read_json(path / "snapshot.json")
            kind = path.name.split("-", 3)[-1]
            label = SNAPSHOT_LABELS.get(kind, kind)
            maps = "、".join(map_label(name) for name in snapshot_maps(info))
            print(f"{index:>4}  {info['created'][:19].replace('T', ' ')}  {label}  {maps}")
        entry = input("输入编号，N 下一页，P 上一页，回车返回：").strip().lower()
        if not entry:
            return None
        if entry == "n" and page + 15 < len(choices):
            page += 15
        elif entry == "p" and page >= 15:
            page -= 15
        elif entry.isdigit() and 1 <= int(entry) <= len(choices):
            return choices[int(entry) - 1]


def menu():
    while True:
        print("\n方舟单机存档管理\n1 现在备份\n2 选时间点回档\n3 打开备份目录\n回车退出")
        action = input("选择：").strip()
        try:
            if not action:
                return
            if action == "1":
                print(f"备份完成：{backup_with_retry(SAVED, ARCHIVE, 'manual').name}")
            elif action == "2":
                require_game_closed()
                with archive_lock(ARCHIVE):
                    recover_restore(SAVED)
                selected = choose_snapshot(ARCHIVE)
                if selected:
                    info = read_json(selected / "snapshot.json")
                    maps = snapshot_maps(info)
                    if len(maps) > 1:
                        print("\n".join(f"{index}. {map_label(name)}" for index, name in enumerate(maps, 1)))
                        choice = input("选择要恢复的地图编号：").strip()
                        if not choice.isdigit() or not 1 <= int(choice) <= len(maps):
                            continue
                        name = maps[int(choice) - 1]
                    elif maps:
                        name = maps[0]
                    else:
                        raise RuntimeError("这份快照没有可选地图")
                    print(f"{map_label(name)} 备份时间 {info['created']}，地图写盘 {world_write_time(info, name)}")
                    print(f"启用 Mod：{','.join(info['mods'] or []) or '无或未知'}")
                    notice = riding_notice(selected, info, name)
                    if notice:
                        print(notice)
                    if input("生物位置随地图恢复。恢复所选地图、共用角色和 Mod 存档请输入 YES：").strip() == "YES":
                        rescue = restore_snapshot(SAVED, ARCHIVE, selected, name)
                        print(f"回档完成。回档前的进度已备份：{rescue.name}")
            elif action == "3":
                os.startfile(ARCHIVE)
        except Exception as err:
            logging.error("%s", err)
            print(f"操作未完成：{err}")


def run_auto(kind="auto"):
    state = BACKUP_DIR / "auto-status.json"
    try:
        previous = read_json(state)
        failures = int(previous.get("failures", 0))
    except (OSError, TypeError, ValueError, AttributeError):
        failures = 0
    try:
        ARCHIVE.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=ARCHIVE / "backup.log", encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        path = backup_with_retry(SAVED, ARCHIVE, kind)
        if path:
            runtime.atomic(state, {"time": datetime.now().isoformat(timespec="seconds"),
                                   "failures": 0, "last": path.name if path else "无变更"})
        return 0
    except Exception as error:
        failures += 1
        logging.exception("自动备份失败")
        with contextlib.suppress(OSError):
            runtime.atomic(state, {"time": datetime.now().isoformat(timespec="seconds"),
                                   "failures": failures, "error": str(error)})
        if failures == 2 or failures % 12 == 0 or (failures == 1 and "空间不足" in str(error)):
            with contextlib.suppress(OSError):
                runtime.notify(f"方舟自动备份失败 {failures} 次 · {error}")
        return 1


def main():
    parser = argparse.ArgumentParser(description="ARK: Survival Ascended save backups")
    parser.add_argument("mode", nargs="?", choices=("menu", "auto", "backup"), default="menu")
    args = parser.parse_args()
    if args.mode == "auto":
        return run_auto()
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=ARCHIVE / "backup.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    try:
        if args.mode == "menu":
            menu()
        else:
            path = backup_with_retry(SAVED, ARCHIVE, "auto" if args.mode == "auto" else "manual")
            if path and sys.stdout is not None:
                print(path)
        return 0
    except (EOFError, KeyboardInterrupt):
        return 1
    except Exception as err:
        logging.exception("%s", err)
        if sys.stderr is not None:
            print(err, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
