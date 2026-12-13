import argparse
import contextlib
import csv
import hashlib
import json
import logging
import msvcrt
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path


BACKUP_DIR = Path(__file__).resolve().parent
SAVED = BACKUP_DIR.parent / "ShooterGame" / "Saved"
ARCHIVE = BACKUP_DIR / "Auto Backups"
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


def detected_map(saved):
    # A disk write is evidence of a saved world, not of a player still in-game.
    root = saved / MAP_ROOT
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        return None, False
    now = time.time()
    recent = set()
    for folder in root.iterdir():
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            continue
        for world in folder.glob("*.ark"):
            for suffix in ("", "-wal", "-journal"):
                file = world.with_name(world.name + suffix)
                try:
                    if not file.is_symlink() and 0 <= now - file.stat().st_mtime <= 600:
                        recent.add(folder.name)
                except FileNotFoundError:
                    continue
    if len(recent) != 1:
        return None, False
    name = recent.pop()
    map_folder(name)
    return name, True


def last_configured_map(saved):
    settings = saved / SETTINGS
    if not settings.is_file():
        return None
    match = LAST_PLAYED.search(settings.read_bytes())
    if not match:
        return None
    name = match[1].strip().decode("utf-8")
    return name if (saved / map_folder(name)).is_dir() else None


def backup_map(saved, kind):
    name, active = detected_map(saved)
    if active or kind == "auto":
        return name
    if game_is_running():
        return None
    return last_configured_map(saved)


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
        return []
    match = ACTIVE_MODS.search(config.read_bytes())
    if not match or not match[2].strip():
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

    def __post_init__(self):
        if self.mode not in MODES:
            raise ValueError("未知的保留策略")
        for key, value in asdict(self).items():
            if key != "mode" and (type(value) is not int or not (0 if key == "rescue" else 1) <= value <= 9999):
                raise ValueError("保留数量和时间须为 1 到 9999 的整数")
        if not self.full_hours < self.hourly_hours < self.daily_days * 24:
            raise ValueError("每小时保留的截止时间须晚于全部保留，且早于按天保留的截止时间")

    @property
    def enabled(self):
        return self.mode != "all" or self.rescue > 0

    def description(self):
        return {"all": "自动备份全部保留", "count": f"自动备份保留最近 {self.count} 份",
                "days": f"自动备份保留最近 {self.days} 天",
                "tiered": f"最近 {self.full_hours} 小时全留，至 {self.hourly_hours} 小时每小时留一份，至 {self.daily_days} 天每天留一份"}[self.mode]


def load_policy(archive):
    try:
        data = read_json(archive / POLICY_FILE)
    except FileNotFoundError:
        return Retention()
    if not isinstance(data, dict) or data.keys() != asdict(Retention()).keys():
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


def retention_plan(entries, policy, now, only_map=None):
    # Preview and execution share this planner. Old collections have no single map.
    groups = {}
    for path, info in entries:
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
    entries = {p: read_json(p / "snapshot.json") for p in snapshots(archive)}
    plan = retention_plan(entries.items(), policy, time.time(), name)
    if not plan:
        return
    info = entries[latest]
    if latest in plan or info["map"] != name or info["raw"] or not latest.name.endswith("-auto"):
        raise ValueError("最新自动备份异常，取消清理")
    for item, checksum in checked_files(latest, info).items():
        if digest(item) != checksum:
            raise ValueError(f"新备份校验失败，取消清理 {item.name}")
    for path in plan:
        try:
            checked_files(path, entries[path])
            shutil.rmtree(path)
            logging.info("按保留策略清理 %s %s", name, path.name)
        except (ValueError, OSError) as error:
            logging.warning("跳过清理 %s：%s", path.name, error)


def latest_regular(archive, map_name):
    for path in snapshots(archive):
        info = read_json(path / "snapshot.json")
        if not info["raw"] and map_name in snapshot_maps(info):
            return path, info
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
    previous, old = latest_regular(archive, map_name)
    if kind == "auto" and old.get("map") == map_name and source == old["source"] and mods == old["mods"]:
        return None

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
        if not raw and (is_active or kind == "auto") and active_map != map_name:
            raise BlockingIOError("地图已切换，正在重新检查")
        name = f"{timestamp()}-{kind}"
        info = {"created": datetime.now().astimezone().isoformat(timespec="seconds"),
                "map": map_name, "raw": raw, "mods": mods, "source": source, "files": records}
        write_json(stage / "snapshot.json", info)
        return stage.rename(archive / name)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def backup_with_retry(saved, archive, kind):
    with archive_lock(archive):
        for attempt in range(3):
            try:
                name = backup_map(saved, kind)
                if not name:
                    if kind == "auto":
                        return None
                    raise RuntimeError("暂时无法识别唯一的地图。请等待游戏写入地图存档，或退出游戏后再试。")
                path = make_backup(saved, archive, kind, name)
                if path:
                    logging.info("备份完成 %s %s", name, path.name)
                    if kind == "auto":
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
    if path.anchor or len(path.parts) < 2 or path.parts[0] not in FOLDERS or ".." in path.parts:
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


def restore_snapshot(saved, archive, snapshot, map_name):
    with archive_lock(archive):
        require_game_closed()
        recover_restore(saved)
        info = read_json(snapshot / "snapshot.json")
        if map_name not in snapshot_maps(info):
            raise ValueError("这份备份没有所选地图")
        map_target = map_folder(map_name)
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=saved) as tmp:
            stage = Path(tmp) / "transaction"
            incoming = stage / "incoming"
            incoming.mkdir(parents=True)
            for name, checksum in files_for_map(info["files"], map_name).items():
                relative = check_path(name)
                target = incoming / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(snapshot / "Saved" / relative, target)
                if digest(target) != checksum:
                    raise RuntimeError(f"快照校验失败 {name}")

            targets = [map_target, *SHARED_FOLDERS]
            if active_mods(saved) != info["mods"]:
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
            logging.info("地图 %s 已回档到 %s；操作前已备份到 %s", map_name, snapshot.name, rescue.name)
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
                    print(f"{map_label(name)} 回档到 {info['created']}，启用 Mod：{','.join(info['mods']) or '无'}")
                    if input("所选地图、共用角色和 Mod 存档会回到该时间点。输入 YES 确认：").strip() == "YES":
                        rescue = restore_snapshot(SAVED, ARCHIVE, selected, name)
                        print(f"回档完成。回档前的进度已备份：{rescue.name}")
            elif action == "3":
                os.startfile(ARCHIVE)
        except Exception as err:
            logging.error("%s", err)
            print(f"操作未完成：{err}")


def main():
    parser = argparse.ArgumentParser(description="ARK: Survival Ascended save backups")
    parser.add_argument("mode", nargs="?", choices=("menu", "auto", "backup"), default="menu")
    args = parser.parse_args()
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
