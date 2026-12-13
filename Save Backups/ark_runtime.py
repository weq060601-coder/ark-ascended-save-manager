"""Windows integration shared by the source and portable builds."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
import winreg

VERSION = "1.1.0"
REPO = "weq060601-coder/ark-ascended-save-manager"
URL = "https://github.com/" + REPO
FROZEN = getattr(sys, "frozen", False)
HOME = Path(sys.executable if FROZEN else __file__).resolve().parent
CONFIG = HOME / "locations.json"
GAME = Path("ShooterGame/Binaries/Win64/ArkAscended.exe")
AUTO = "ARK Survival Ascended - Save Backup (5 min)"
WATCH = "ARK Survival Ascended - Open Save Manager with Game"


def atomic(path, obj):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf8") as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def steam_games():
    if (HOME.parent / GAME).is_file():
        yield HOME.parent
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = Path(winreg.QueryValueEx(key, "SteamPath")[0])
    except OSError:
        return
    libraries = [steam]
    try:
        data = (steam / "steamapps/libraryfolders.vdf").read_text(encoding="utf8")
        libraries += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', data)]
    except OSError:
        pass
    for library in libraries:
        root = library / "steamapps/common/ARK Survival Ascended"
        if (root / GAME).is_file():
            yield root.resolve()


def locations():
    if CONFIG.exists():
        data = json.loads(CONFIG.read_text(encoding="utf8"))
        game, archive = Path(data["game"]), Path(data["archive"])
        if not game.is_absolute() or not archive.is_absolute():
            raise ValueError("位置配置无效")
    else:
        game = next(steam_games(), HOME.parent)
        archive = game / "Save Backups/Auto Backups" if (game / GAME).is_file() else HOME / "Auto Backups"
    return game / "ShooterGame/Saved", archive


def configure(game, archive):
    game, archive = Path(game).resolve(), Path(archive).resolve()
    saved = game / "ShooterGame/Saved"
    if not (game / GAME).is_file() or not saved.is_dir():
        raise ValueError("请选择含 ArkAscended.exe 和现有存档的游戏根目录。")
    if archive.is_relative_to(saved.resolve()) or saved.resolve().is_relative_to(archive):
        raise ValueError("备份目录不能与游戏存档目录重叠。")
    archive.mkdir(parents=True, exist_ok=True)
    if any(archive.iterdir()) and not any(archive.glob("[0-9]*/snapshot.json")) and not (archive / ".lock").exists() and not (archive / "backup.log").exists():
        raise ValueError("请选择空文件夹或已有的方舟备份库。")
    with tempfile.TemporaryFile(dir=archive):
        pass
    atomic(CONFIG, {"game": str(game), "archive": str(archive)})


def command(flag):
    if FROZEN:
        return [sys.executable, flag]
    return [str(Path(sys.executable).with_name("pythonw.exe")), "-B", "-X", "utf8",
            str(HOME / "ark_save_gui.pyw"), flag]


def powershell(script, env=None, wait=True):
    exe = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    args = [str(exe), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command",
            "$ErrorActionPreference='Stop';[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script]
    options = dict(env={**os.environ, **(env or {})}, creationflags=subprocess.CREATE_NO_WINDOW)
    if not wait:
        subprocess.Popen(args, **options)
        return
    result = subprocess.run(args, capture_output=True, timeout=50, **options)
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf8", "replace")[:480])
    return result.stdout.decode("utf8", "replace").strip()


def task_action(action):
    if action not in ("status", "enable", "disable", "test"):
        raise ValueError("未知任务操作")
    exe, *args = command("--auto")
    env = {"ARK_A": AUTO, "ARK_W": WATCH, "ARK_EXE": exe, "ARK_HOME": str(HOME),
           "ARK_AUTOCMD": subprocess.list2cmdline(args),
           "ARK_WATCHCMD": subprocess.list2cmdline(command("--watch")[1:]), "ARK_OP": action}
    return powershell(r"""
$names = @($env:ARK_A, $env:ARK_W)
$tasks = @(Get-ScheduledTask -TaskPath '\' | Where-Object { $_.TaskName -in $names })
if ($env:ARK_OP -eq 'status') {
    foreach ($name in $names) {
        $t = $tasks | Where-Object { $_.TaskName -eq $name }
        if ($t) { Write-Output ([string]$t.State) } else { Write-Output 'Missing' }
    }
    exit 0
}
foreach ($task in $tasks) {
    if ($task.Actions.WorkingDirectory -ne $env:ARK_HOME) { throw 'Another installation owns these tasks.' }
}
if ($env:ARK_OP -eq 'disable') {
    foreach ($t in $tasks) {
        Disable-ScheduledTask -InputObject $t | Out-Null
        if ($t.TaskName -eq $env:ARK_W) { Stop-ScheduledTask -TaskName $env:ARK_W }
    }
    exit 0
}
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$p = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$s = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$timers = @((New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)), (New-ScheduledTaskTrigger -AtLogOn -User $user))
$argsList = @($env:ARK_AUTOCMD, $env:ARK_WATCHCMD)
for ($i=0; $i -lt 2; $i++) {
    $a = New-ScheduledTaskAction -Execute $env:ARK_EXE -Argument $argsList[$i] -WorkingDirectory $env:ARK_HOME
    $spec = New-ScheduledTask -Action $a -Trigger $timers[$i] -Principal $p -Settings $s
    if ($env:ARK_OP -eq 'test') { Write-Output $a.Arguments; continue }
    Register-ScheduledTask -TaskName $names[$i] -InputObject $spec -Force | Out-Null
}
if ($env:ARK_OP -eq 'enable') {
    if ((Get-ScheduledTask -TaskName $env:ARK_W).State -eq 'Running') { Stop-ScheduledTask -TaskName $env:ARK_W }
    Start-ScheduledTask -TaskName $env:ARK_W
}
""", env)


def notify(text):
    powershell(r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
try {
    $n.Icon = [Drawing.SystemIcons]::Warning
    $n.Visible = $true
    $n.ShowBalloonTip(10000,'ARK Save Manager',$env:ARK_NOTICE,[Windows.Forms.ToolTipIcon]::Warning)
    Start-Sleep -Seconds 12
} finally { $n.Dispose() }
""", {"ARK_NOTICE": text[:220]}, wait=False)


def update_status():
    # Private repos can be checked with the user's existing Git credential manager.
    try:
        request = urllib.request.Request("https://api.github.com/repos/" + REPO + "/releases/latest",
                                         headers={"User-Agent": "ARK-Save-Manager"})
        with urllib.request.urlopen(request, timeout=7) as response:
            version = json.load(response)["tag_name"].lstrip("v")
    except (OSError, KeyError, ValueError):
        result = subprocess.run(["git", "ls-remote", "--tags", "--refs", URL + ".git", "v*"],
                                capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"})
        versions = re.findall(rb"refs/tags/v(\d+\.\d+\.\d+)\s", result.stdout)
        if not versions:
            raise RuntimeError("无法查询私有仓库，请用已登录的浏览器查看发布页。")
        version = max((v.decode() for v in versions), key=lambda s: tuple(map(int, s.split("."))))
    newer = tuple(map(int, version.split("."))) > tuple(map(int, VERSION.split(".")))
    return ("发现新版本 " if newer else "当前已是最新版本，仓库版本 ") + "v" + version
