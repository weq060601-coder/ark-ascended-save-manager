# 方舟存档管理器 · ARK Survival Ascended

Windows 单机存档的中文桌面工具。可以按地图查看备份时间线、预览清理范围，并在退出游戏后回到指定时间点。只用 Python 标准库，无需游戏插件。

## 快速开始

1. 安装 Windows 版 Python 3.12 或更新版本，包含 Tkinter 和 Python Launcher。开发测试使用 Python 3.13。
2. 下载并解压源码。只把 `Save Backups` 文件夹放到游戏安装根目录，使它与 `ShooterGame` 同级。首次使用前请另存一份重要存档。
3. 双击 `Save Backups\ARK-存档管理.cmd`。如果系统找不到启动器，可以在该目录运行 `python -B -X utf8 ark_save_gui.pyw`。
4. 先点「备份最近的地图」，确认左侧地图和时间线正确，再按需配置下方计划任务。所有快照、策略和日志都保存在同一游戏目录下的 `Save Backups\Auto Backups`。

仅支持默认的 `ShooterGame\Saved` 单机目录。自定义用户数据目录、专用服务器和在线角色不在支持范围内。

## 备份如何选择地图

每次自动检查只读取最近 10 分钟内有 `.ark`、`.ark-wal` 或 `.ark-journal` 写入的地图。有且仅有一张时才备份，数据没有变化则跳过。切图后多张地图同时符合条件会暂时跳过。游戏尚未写入磁盘的进度无法备份，检查间隔也不等于游戏存盘间隔。

手动备份使用同样的判断。无法唯一识别且游戏已退出时，尝试使用配置中的 `LastMapPlayed`。左侧地图列表用于浏览时间线和选择回档目标。

## 自动备份和随游戏启动（可选）

双击启动器只打开窗口。要启用后台功能，请在**游戏目录下的 Save Backups 文件夹**打开 PowerShell，检查并运行以下命令。通过当前用户的 Windows 计划任务每 5 分钟检查一次，并在登录后监视游戏进程。游戏启动时窗口会最小化打开，可从任务栏恢复。无需保持 GUI 开启。

```powershell
$ErrorActionPreference = 'Stop'
$dir = (Get-Location).Path
$backup = (Resolve-Path -LiteralPath '.\ark_save_backup.py').Path
$gui = (Resolve-Path -LiteralPath '.\ark_save_gui.pyw').Path
if (!(Test-Path -LiteralPath '..\ShooterGame\Saved')) { throw 'Check game directory' }
$pythonw = py -3 -c "import sys, tkinter, pathlib; assert sys.version_info >= (3,12); print(pathlib.Path(sys.executable).with_name('pythonw.exe'))"
if (!$pythonw -or !(Test-Path -LiteralPath $pythonw)) { throw 'Python 3.12+ required' }
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$autoName = 'ARK Survival Ascended - Save Backup (5 min)'
$watchName = 'ARK Survival Ascended - Open Save Manager with Game'
if (Get-ScheduledTask -TaskName $autoName,$watchName -ErrorAction SilentlyContinue) { throw 'Existing ARK task found. Check Task Scheduler first.' }
$auto = New-ScheduledTaskAction -Execute $pythonw -Argument ('-B -X utf8 "{0}" auto' -f $backup) -WorkingDirectory $dir
$watch = New-ScheduledTaskAction -Execute $pythonw -Argument ('-B -X utf8 "{0}" --watch' -f $gui) -WorkingDirectory $dir
$every5 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$opts = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $autoName -Action $auto -Trigger $every5 -Principal $principal -Settings $opts
Register-ScheduledTask -TaskName $watchName -Action $watch -Trigger $logon -Principal $principal -Settings $opts
Start-ScheduledTask -TaskName $watchName
```

请在任务计划程序中检查上述两个任务。自动备份日志位于 `Auto Backups\backup.log`。停用时在任务计划程序中结束并禁用相应任务，保留备份文件夹。

## 回档与保留策略

- **回档前先退出游戏。** 选择地图和时间点后，检查 Mod 列表再确认。恢复会替换这张地图的目录、共享的 `LocalProfiles` 和 `SaveGames`，并恢复 `ActiveMods`。其他地图目录保持原样，但共享角色和 Mod 数据会受影响。工具不会下载安装 Mod。
- 回档前会自动保存当前状态。恢复中断后，请先在 GUI 处理未完成的回档。只恢复自己信任的快照。
- 自动清理默认关闭。可选全部保留、按份数、按天数、分时段。各地图单独计算，回档前备份可另设数量。手动备份和旧版多地图快照不会自动清理。
- 保存策略时不删除文件。某张地图的新自动快照通过校验后，才会按当时的策略永久清理该地图的过期快照。
- 支持 NTFS 硬链接复用未变文件，请勿直接编辑快照。游戏盘故障会同时影响原始存档和本地备份，重要进度请另存到其他设备。

## 测试

在源码根目录执行 `python -B -X utf8 -m unittest discover -s tests -v`。测试使用合成存档和临时文件夹，覆盖单地图筛选、SQLite WAL、回档范围和保留策略。
