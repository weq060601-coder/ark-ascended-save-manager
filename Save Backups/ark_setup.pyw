"""One-click offline installer. The bundled ZIP is also the portable release."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import zipfile

import ark_runtime as runtime


def payload():
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1] / "build")) / "portable.zip"


def destination(game):
    game = game.resolve()
    if not (game / runtime.GAME).is_file():
        raise ValueError("请选择包含 ShooterGame 文件夹的方舟：生存飞升安装目录。")
    home = game / "Save Backups"
    archive = home / "Auto Backups"
    config = home / "locations.json"
    if config.exists():
        data = json.loads(config.read_text(encoding="utf8"))
        if Path(data["game"]).resolve() != game:
            raise ValueError("原管理器使用另一游戏目录，请先在原管理器中核对路径。")
        archive = Path(data["archive"])
        if not archive.is_absolute():
            raise ValueError("原备份目录无效，请先在原管理器中核对路径。")
    return home, archive


def deploy(game, package):
    home, archive = destination(game)
    apps = home / "ARKSaveManagerApp"
    folder = apps / ("v" + runtime.VERSION)
    if any(p.is_symlink() or p.is_junction() for p in (home, apps, folder)):
        raise ValueError("安装目录已重定向，请使用正常的游戏目录。")
    apps.mkdir(parents=True, exist_ok=True)
    archive.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=archive):
        pass
    with zipfile.ZipFile(package) as bundle:
        # Stage a complete version next to the previous one. Never replace saved games.
        with tempfile.TemporaryDirectory(dir=apps, prefix=".setup-") as tmp:
            work = Path(tmp) / "ARKSaveManager"
            bundle.extractall(tmp)
            if not (work / "ARKSaveManager.exe").is_file() or not (work / "_internal").is_dir():
                raise ValueError("安装包不完整，请重新下载。")
            if not folder.exists():
                work.rename(folder)
            else:
                for item in work.rglob("*"):
                    if item.is_file():
                        old = folder / item.relative_to(work)
                        if not old.is_file() or old.read_bytes() != item.read_bytes():
                            raise ValueError("已安装的同版本文件不同，请退出管理器并移走版本子目录后重试。")
    return folder / "ARKSaveManager.exe"


def shortcut(program, home):
    runtime.powershell(r"""
$dir = [Environment]::GetFolderPath('DesktopDirectory')
$link = Join-Path $dir $env:ARK_LINK
$w = New-Object -ComObject WScript.Shell
$shortcut = $w.CreateShortcut($link)
if ((Test-Path -LiteralPath $link) -and $shortcut.TargetPath -ne $env:ARK_TARGET -and
    $shortcut.TargetPath -notlike '*\ARKSaveManagerApp\*\ARKSaveManager.exe') { throw 'Shortcut already exists' }
$shortcut.TargetPath = $env:ARK_TARGET
$shortcut.WorkingDirectory = $env:ARK_WORK
$shortcut.Save()
""", {"ARK_TARGET": str(program), "ARK_WORK": str(home), "ARK_LINK": "方舟存档管理器.lnk"})


def install(game, package, desktop=True):
    home, _ = destination(game)
    # Leave other installations untouched, including their custom archive paths.
    if "Elsewhere" in runtime.task_action("status", home).split():
        raise ValueError("另一目录已有方舟计划任务。请先在旧版设置中停用两个任务，再安装。")
    program = deploy(game, package)
    runtime.enable_and_verify(home, program)
    warning = ""
    if desktop:
        try:
            shortcut(program, home)
        except Exception:
            warning = "桌面快捷方式未创建。可直接打开 " + str(program)
    return program, warning


def main():
    root = tk.Tk()
    root.title("方舟存档管理器  ·  安装")
    root.configure(bg="#f1f5f9")
    root.resizable(False, False)
    games = list(dict.fromkeys(runtime.steam_games()))
    location = tk.StringVar(value=str(games[0]) if games else "")
    desktop = tk.BooleanVar(value=True)
    font = "Microsoft YaHei UI"
    navy, teal, muted = "#15263c", "#087c6f", "#51627a"
    header = tk.Frame(root, bg=navy, padx=24, pady=17)
    header.pack(fill="x")

    def text(parent, title, size=10, color=navy, bold=False):
        return tk.Label(parent, text=title, fg=color, bg=parent.cget("bg"),
                        font=(font, size, "bold" if bold else "normal"), anchor="w", justify="left")

    text(header, "方舟存档管理器", 17, "white", True).pack(side="left")
    text(header, "Windows   /   v" + runtime.VERSION, 9, "#a9cbda").pack(side="right")
    body = tk.Frame(root, bg="white", padx=22, pady=17)
    body.pack(fill="x", padx=16, pady=16)
    text(body, "游戏安装目录", 10, navy, True).pack(anchor="w")
    row = tk.Frame(body, bg="white")
    row.pack(fill="x", pady=8)
    picker = ttk.Combobox(row, textvariable=location, values=games, width=57, font=(font, 9))
    picker.pack(side="left", fill="x", expand=True, ipady=4)

    def browse():
        selected = filedialog.askdirectory(title="选择 ARK Survival Ascended 文件夹", parent=root)
        if selected:
            location.set(selected)

    select = ttk.Button(row, text="浏览", command=browse)
    select.pack(side="left", padx=(8, 0), ipady=3)
    path = text(body, "", 9, muted)
    path.configure(wraplength=545)
    path.pack(anchor="w", pady=(1, 13))
    tk.Frame(body, height=1, bg="#dbe4ec").pack(fill="x")
    text(body, "安装后自动开启", 10, navy, True).pack(anchor="w", pady=(13, 5))
    text(body, "登录 Windows 后监视游戏，启动方舟时最小化打开管理器\n每 5 分钟检查存档，退出游戏后补查一次", 10, muted).pack(anchor="w")
    box = tk.Checkbutton(body, variable=desktop, text="创建桌面快捷方式", bg="white", activebackground="white",
                         font=(font, 10), fg=teal, highlightthickness=0, bd=0)
    box.pack(anchor="w", pady=(12, 0))
    footer = tk.Frame(root, bg=root.cget("bg"))
    footer.pack(fill="x", padx=20, pady=(0, 16))
    status = text(footer, "", 9, muted)
    status.configure(wraplength=375)
    status.pack(side="left")

    def update(*_):
        try:
            if not location.get():
                raise ValueError("未找到游戏，请点「浏览」选择游戏根目录。")
            home, archive = destination(Path(location.get()))
            path.configure(text="备份目录\n" + str(archive))
            status.configure(text="保留现有存档和备份策略。", fg=muted)
            button.configure(state="normal")
        except Exception as error:
            path.configure(text="请选择正确的游戏根目录。")
            status.configure(text=str(error), fg="#a24536")
            button.configure(state="disabled")

    pool = ThreadPoolExecutor(max_workers=1)
    def start():
        game = Path(location.get()).resolve()
        for widget in (select, picker, button, box):
            widget.configure(state="disabled")
        root.protocol("WM_DELETE_WINDOW", lambda: None)
        status.configure(text="正在安装并验证随游戏启动，预计需要 10 到 30 秒…")
        result = pool.submit(install, game, payload(), desktop.get())

        def check():
            if not result.done():
                root.after(150, check)
                return
            root.protocol("WM_DELETE_WINDOW", root.destroy)
            try:
                program, warning = result.result()
                if warning:
                    messagebox.showwarning("自动启动已启用", warning, parent=root)
                status.configure(text="安装完成，后台监视运行正常。正在打开管理器…", fg=teal)
                subprocess.Popen([str(program)], cwd=program.parent)
                root.after(1800, root.destroy)
            except Exception as error:
                for widget in (select, picker, button, box):
                    widget.configure(state="normal")
                status.configure(text="部署未完成，请检查提示后重试。", fg="#a24536")
                messagebox.showerror("安装未完成", str(error), parent=root)
        check()

    button = tk.Button(footer, text="一键安装并启用", command=start, font=(font, 11, "bold"),
                       bg=teal, fg="white", activebackground="#07695f", activeforeground="white",
                       padx=18, pady=9, relief="flat", cursor="hand2")
    button.pack(side="right")
    location.trace_add("write", update)
    update()
    root.mainloop()
    pool.shutdown(wait=False)


if __name__ == "__main__":
    main()
