import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import sys


import ark_runtime as runtime

TITLE = "方舟存档管理"


def new_session(previous, current):
    # A fast restart can replace one PID with another between two polls.
    return bool(current) and not previous.intersection(current)


def watch_game():
    import subprocess
    import time

    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
            ("default_heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
            ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for function in (kernel.Process32FirstW, kernel.Process32NextW):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        function.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    game_names = {"arkascended.exe", "arkascended_be.exe"}

    def game_processes():
        snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            found = set()
            entry = ProcessEntry()
            entry.size = ctypes.sizeof(entry)
            more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                if entry.name.lower() in game_names:
                    found.add(entry.pid)
                more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            return found
        finally:
            kernel.CloseHandle(snapshot)

    import ark_save_backup as saves

    def launch(flag):
        return subprocess.Popen(runtime.command(flag), cwd=runtime.HOME, creationflags=subprocess.CREATE_NO_WINDOW)

    last_pids = set()
    next_pulse = 0
    retry = None
    last = None
    previous = {}
    while True:
        if time.monotonic() >= next_pulse:
            runtime.heartbeat()
            next_pulse = time.monotonic() + 10
        pids = game_processes()
        if new_session(last_pids, pids):
            retry = 0
            child = launch("--minimized")
            previous, last = {}, None
        elif pids and retry is not None and child.poll() is not None:
            if child.returncode and retry < 2:
                retry += 1
                child = launch("--minimized")
            else:
                retry = None
        if pids:
            try:
                saved, _ = runtime.locations()
                times = saves.world_times(saved)
                if previous:
                    changed = [n for n, t in times.items() if previous.get(n) != t]
                    if len(changed) == 1 and changed[0] != last:
                        launch("--auto")
                        last = changed[0]
                previous = times
            except (OSError, ValueError):
                pass
        if last_pids and not pids:
            time.sleep(3)
            if not game_processes():
                launch("--exit-backup")
        last_pids = pids
        time.sleep(2)


def show_gui(minimized):
    import contextlib
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from datetime import datetime
    import logging
    import time
    import tkinter as tk
    from tkinter import messagebox, ttk

    import ark_save_backup as saves

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    install_id = hashlib.sha256(str(saves.BACKUP_DIR).casefold().encode("utf-8")).hexdigest()[:16]
    mutex = kernel.CreateMutexW(None, False, f"Local\\ARKSaveManager-{install_id}")
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    already_open = ctypes.get_last_error() == 183
    if already_open:
        kernel.CloseHandle(mutex)
        if not minimized:
            user32 = ctypes.WinDLL("user32")
            user32.FindWindowW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR)
            user32.FindWindowW.restype = wintypes.HWND
            user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
            user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
            window = user32.FindWindowW(None, TITLE)
            if window:
                user32.ShowWindow(window, 9)
                user32.SetForegroundWindow(window)
        return

    background, card, text, muted = "#f3f5f9", "#ffffff", "#19263b", "#5e6e85"
    accent, hover, selection, border = "#087c6f", "#08675e", "#e4f4ef", "#e0e6ef"
    rail, rail_text, rail_muted, rail_selection = "#152238", "#eff6ff", "#a9b9ce", "#29435a"
    font = "Microsoft YaHei UI"

    def mod_text(mods):
        return "未知 · 保留当前配置" if mods is None else "、".join(mods) or "无"

    def time_label(info):
        return datetime.fromisoformat(info["created"]).astimezone().strftime("%Y-%m-%d  %H:%M:%S")

    class Panel(tk.Canvas):
        def __init__(self, parent):
            super().__init__(parent, bg=background, highlightthickness=0, bd=0)
            self.content = tk.Frame(self, bg=card)
            self.shape = self.create_polygon(0, 0, 0, 0, 0, 0, smooth=True, fill=card, outline=border)
            self.inner = self.create_window(16, 14, anchor="nw", window=self.content)
            self.bind("<Configure>", self.resize)

        def resize(self, event):
            w, h = event.width - 1, event.height - 1
            r = min(15, w / 2, h / 2)
            self.coords(self.shape, r, 1, w - r, 1, w, 1, w, r, w, h - r, w, h,
                        w - r, h, r, h, 1, h, 1, h - r, 1, r, 1, 1, r, 1)
            self.itemconfigure(self.inner, width=max(1, w - 32), height=max(1, h - 29))

    def button_background(root, fill, stroke):
        size, radius = 24, 9
        asset = tk.PhotoImage(master=root, width=size, height=size)
        for y in range(size):
            for x in range(size):
                dx = x - max(radius, min(x, size - radius - 1))
                dy = y - max(radius, min(y, size - radius - 1))
                distance = dx * dx + dy * dy
                if distance <= radius * radius:
                    edge = x == 0 or y == 0 or x == size - 1 or y == size - 1 or distance > (radius - 1) ** 2
                    asset.put(stroke if edge else fill, (x, y))
        return asset

    class SaveManager:
        def __init__(self, root):
            self.root = root
            self.root.title(TITLE)
            self.root.geometry("1090x654")
            self.root.minsize(980, 610)
            self.root.configure(bg=background)
            self.root.protocol("WM_DELETE_WINDOW", self.close)
            self.root.columnconfigure(1, weight=1)
            self.root.rowconfigure(0, weight=1)
            self.snapshots = {}
            self.health_results = {}
            self.task_detail = "正在读取任务状态…"
            self.snapshot_ids = None
            self.same_world = {}
            self.maps = []
            self.browsing_map = None
            self.last_map = None
            self.playing = False
            self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ArkSave")
            self.future = None

            style = ttk.Style(root)
            style.theme_use("clam")
            style.configure("TButton", font=(font, 10), padding=(14, 9), background=background, foreground=text)
            style.map("TButton", foreground=[("disabled", muted)])
            style.configure("Primary.TButton", background=background, foreground="white")
            style.configure("Restore.TButton", background=card, foreground=hover)
            style.configure("Policy.TButton", background=rail, foreground=rail_text, padding=(8, 9))
            style.configure("Choice.TButton", background=card, foreground=text, padding=(10, 7))
            style.configure("Chosen.TButton", background=card, foreground=hover, padding=(10, 7))
            style.configure("Policy.TCheckbutton", background=card, foreground=text, font=(font, 10))
            style.map("Policy.TCheckbutton", background=[("active", card)])
            self.button_assets = []
            for name, fill, stroke, highlighted in (("TButton", card, border, "#edf3fa"),
                                                     ("Policy.TButton", rail_selection, "#36576f", "#36576f"),
                                                     ("Choice.TButton", card, border, background),
                                                     ("Chosen.TButton", selection, accent, "#d1f0e6"),
                                                     ("Primary.TButton", accent, accent, hover),
                                                     ("Restore.TButton", selection, "#cce8df", "#cfeae1")):
                normal = button_background(root, fill, stroke)
                active = button_background(root, highlighted, stroke)
                disabled = button_background(root, background, border)
                focused = button_background(root, fill, accent if name != "Primary.TButton" else "#073f39")
                self.button_assets.extend((normal, active, disabled, focused))
                element = f"Ark.{name}.background"
                style.element_create(element, "image", normal, ("disabled", disabled), ("pressed", active),
                                     ("active", active), ("focus", focused), border=10, sticky="nsew")
                style.layout(name, [(element, {"sticky": "nsew", "children": [
                    ("Button.padding", {"sticky": "nsew", "children": [("Button.label", {"sticky": "nsew"})]})
                ]})])
            style.configure("Treeview", rowheight=36, background=card, fieldbackground=card,
                            foreground=text, font=(font, 10), borderwidth=0)
            style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
            style.configure("Treeview.Heading", background="#f0f4fa", foreground=muted,
                            font=(font, 9, "bold"), padding=(11, 8), relief="flat", borderwidth=0)
            style.map("Treeview", background=[("selected", selection)], foreground=[("selected", text)])
            style.configure("Map.Treeview", rowheight=28, background=rail, fieldbackground=rail, foreground=rail_text)
            style.map("Map.Treeview", background=[("selected", rail_selection)], foreground=[("selected", "white")])
            style.configure("Timeline.Vertical.TScrollbar", background="#cfdae8", troughcolor=card,
                            bordercolor=card, lightcolor="#cfdae8", darkcolor="#cfdae8", arrowsize=8, width=8)
            style.layout("Timeline.Vertical.TScrollbar", [("Vertical.Scrollbar.trough", {"sticky": "ns",
                          "children": [("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "ns"})]})])

            sidebar = tk.Frame(root, bg=rail, width=186)
            sidebar.grid(row=0, column=0, sticky="nsw")
            sidebar.pack_propagate(False)
            self.label(sidebar, TITLE, size=15, bold=True, color=rail_text, surface=rail).pack(anchor="w", padx=16, pady=(24, 25))
            self.label(sidebar, "地图", color=rail_muted, surface=rail).pack(anchor="w", padx=17, pady=(0, 7))

            task_summary = tk.Frame(sidebar, bg="#20314a")
            task_summary.pack(side="bottom", fill="x", padx=13, pady=(9, 16))
            self.label(task_summary, "●  自动备份", bold=True, color="#b2f0dc", surface="#20314a").pack(anchor="w", padx=12, pady=(9, 3))
            self.task_label = self.label(task_summary, "正在检查计划任务", size=9, color=rail_muted, surface="#20314a")
            self.task_label.pack(anchor="w", padx=12, pady=(0, 5))
            self.root.after(200, self.task_status)
            ttk.Button(sidebar, text="设置与更新", style="Policy.TButton", command=self.settings).pack(
                side="bottom", fill="x", padx=13, pady=(4, 0))
            self.policy_button = ttk.Button(sidebar, text="备份保留策略", style="Policy.TButton", command=self.edit_policy)
            self.policy_button.pack(side="bottom", fill="x", padx=13, pady=(6, 3))
            self.policy_status = self.label(task_summary, "", size=9, color=rail_muted, surface="#20314a")
            self.policy_status.pack(anchor="w", padx=12, pady=(0, 10))
            self.read_policy()
            self.map_picker = ttk.Treeview(sidebar, columns=("name",), show="", selectmode="browse",
                                         style="Map.Treeview", height=9)
            self.map_picker.column("name", width=155, minwidth=120)
            self.map_picker.pack(fill="both", expand=True, padx=10)
            self.map_picker.bind("<<TreeviewSelect>>", self.select_map)

            workspace = tk.Frame(root, bg=background)
            workspace.grid(row=0, column=1, sticky="nsew")
            workspace.columnconfigure(0, weight=1)
            workspace.rowconfigure(1, weight=1)

            header = tk.Frame(workspace, bg=background)
            header.grid(row=0, column=0, sticky="ew", padx=24, pady=(22, 15))
            headings = tk.Frame(header, bg=background)
            headings.pack(side="left")
            self.heading = self.label(headings, "备份记录", size=23, bold=True, surface=background)
            self.heading.pack(anchor="w")
            self.map_activity = self.label(headings, "", color=muted, surface=background)
            self.map_activity.pack(anchor="w", pady=(4, 0))
            actions = tk.Frame(header, bg=background)
            actions.pack(side="right")
            ttk.Button(actions, text="健康检查", command=self.health).pack(side="left", padx=(0, 8))
            ttk.Button(actions, text="备份目录", command=self.open_folder).pack(side="left", padx=(0, 8))
            self.backup_button = ttk.Button(actions, text="备份最近的地图", style="Primary.TButton", command=self.backup)
            self.backup_button.pack(side="left")

            body = tk.Frame(workspace, bg=background)
            body.grid(row=1, column=0, sticky="nsew", padx=24)
            body.columnconfigure(0, weight=5, minsize=322)
            body.columnconfigure(1, weight=4, minsize=255)
            body.rowconfigure(0, weight=1)
            timeline = Panel(body)
            timeline.grid(row=0, column=0, sticky="nsew", padx=(0, 13))
            timeline_header = tk.Frame(timeline.content, bg=card)
            timeline_header.pack(fill="x", pady=(1, 14))
            self.label(timeline_header, "备份时间线", size=13, bold=True).pack(side="left")
            self.count = self.label(timeline_header, "", size=9, color=muted)
            self.count.pack(side="right")

            rows = tk.Frame(timeline.content, bg=card)
            rows.pack(fill="both", expand=True)
            self.tree = ttk.Treeview(rows, columns=("when", "world", "kind"), show="headings", selectmode="browse", height=7)
            for key, title, width in (("when", "备份时间", 166), ("world", "地图写盘", 90), ("kind", "来源", 66)):
                self.tree.heading(key, text=title, anchor="w")
                self.tree.column(key, width=width, minwidth=55, stretch=key == "when", anchor="w")
            self.tree.tag_configure("alternate", background="#f7f9fc")
            self.scrollbar = ttk.Scrollbar(rows, orient="vertical", style="Timeline.Vertical.TScrollbar", command=self.tree.yview)
            self.tree.configure(yscrollcommand=self.update_scrollbar)
            self.tree.pack(side="left", fill="both", expand=True)
            self.tree.bind("<<TreeviewSelect>>", self.show_details)

            details = Panel(body)
            details.grid(row=0, column=1, sticky="nsew")
            self.restore_button = ttk.Button(details.content, text="恢复所选备份", style="Restore.TButton", command=self.restore)
            self.restore_button.pack(side="bottom", fill="x", pady=(10, 1))
            fields = tk.Frame(details.content, bg=card)
            fields.pack(fill="both", expand=True)
            title_row = tk.Frame(fields, bg=card)
            title_row.pack(fill="x")
            self.label(title_row, "快照详情", size=13, bold=True).pack(side="left")
            self.pin_button = ttk.Button(title_row, text="锁定", style="Choice.TButton", command=self.toggle_pin)
            self.pin_button.pack(side="right")
            time_block = tk.Frame(fields, bg="#eef6fb")
            time_block.pack(fill="x", pady=(14, 14))
            self.selected_date = self.label(time_block, "", size=9, color=muted, surface="#eef6fb")
            self.selected_date.pack(anchor="w", padx=12, pady=(9, 0))
            self.selected_time = self.label(time_block, "", size=22, bold=True, surface="#eef6fb")
            self.selected_time.pack(anchor="w", padx=12, pady=(1, 7))
            self.selected_summary = self.label(fields, "", color=muted)
            self.selected_summary.pack(fill="x")
            self.label(fields, "回档范围", size=9, bold=True).pack(anchor="w", pady=(13, 3))
            self.selected_maps = self.label(fields, "", size=9, color=muted)
            self.selected_maps.pack(fill="x")
            self.label(fields, "启用的 Mod", size=9, bold=True).pack(anchor="w", pady=(13, 3))
            self.selected_mods = self.label(fields, "", color=muted)
            self.selected_mods.pack(fill="x")
            fields.bind("<Configure>", self.wrap_details)

            footer = tk.Frame(workspace, bg=background)
            footer.grid(row=2, column=0, sticky="ew", padx=25, pady=(10, 13))
            self.status = self.label(footer, "", size=9, color=muted, surface=background)
            self.status.pack(side="left")
            self.location = self.label(footer, f"v{runtime.VERSION}   ·   {saves.ARCHIVE.drive} 备份库",
                                       size=9, color=muted, surface=background)
            self.location.pack(side="right")
            self.refresh()
            self.root.after(15000, self.periodic_refresh)

        @staticmethod
        def label(parent, value, size=10, bold=False, color=text, surface=card):
            return tk.Label(parent, text=value, font=(font, size, "bold" if bold else "normal"),
                            fg=color, bg=surface, anchor="w", justify="left", bd=0)

        def wrap_details(self, event):
            for label in (self.selected_summary, self.selected_maps, self.selected_mods):
                label.configure(wraplength=max(140, event.width - 2))

        def read_policy(self):
            try:
                self.policy = saves.load_policy(saves.ARCHIVE)
                self.policy_status.configure(text="清理已关闭" if not self.policy.enabled else
                                             (f"容量目标 {self.policy.limit_gib} GiB" if self.policy.limit_gib else
                                              "仅清理回档前备份" if self.policy.mode == "all" else
                                              "自动清理 · " + saves.MODES[self.policy.mode]))
            except (ValueError, OSError, TypeError):
                self.policy = None
                self.policy_status.configure(text="策略异常 · 暂停清理")

        def dialog(self, title, subtitle):
            win = tk.Toplevel(self.root, bg=background)
            win.withdraw()
            win.title(title)
            win.transient(self.root)
            win.resizable(False, False)
            header = tk.Frame(win, bg=background)
            header.pack(fill="x", padx=22, pady=(16, 12))
            self.label(header, title, 16, True, surface=background).pack(side="left")
            self.label(header, subtitle, 9, color=muted, surface=background).pack(side="right")
            content = tk.Frame(win, bg=card, padx=18, pady=15, highlightthickness=1, highlightbackground=border)
            content.pack(fill="both", expand=True, padx=20)
            actions = tk.Frame(win, bg=background)
            actions.pack(fill="x", padx=20, pady=(12, 16))
            win.bind("<Escape>", lambda _: win.destroy())
            return win, content, actions

        def present(self, win):
            win.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_reqheight()) // 2
            win.geometry(f"+{max(0,x)}+{max(0,y)}")
            win.deiconify()
            win.grab_set()
            win.focus_set()

        def task_status(self):
            if hasattr(self, "next_status"):
                self.root.after_cancel(self.next_status)
            self.next_status = self.root.after(60000, self.task_status)
            task = self.pool.submit(runtime.task_action, "status")

            def poll():
                if not task.done():
                    self.root.after(200, poll)
                    return
                if task.exception():
                    self.task_label.configure(text="任务状态未知")
                    self.task_detail = "无法查询 Windows 计划任务"
                    return
                states = task.result().split()
                enabled = states[:1] in (["Ready"], ["Running"])
                running = states[1:] == ["Running"] and runtime.watching()
                self.task_label.configure(text="每 5 分钟 · 联动正常" if enabled and running else
                                          "游戏联动未就绪" if enabled else "定时备份未启用")
                if "Elsewhere" in states:
                    self.task_detail = "已由另一安装目录管理定时任务"
                    return
                self.task_detail = ("定时备份" + ("已启用" if enabled else "未启用") + "   ·   随游戏启动" +
                                    ("运行中" if running else "未就绪"))
            poll()

        def toggle_pin(self):
            current = self.selected()
            if not current:
                return
            try:
                locked = saves.toggle_pin(saves.ARCHIVE, current[0])
                self.populate(current[0].name)
                self.show_details()
                self.status.configure(text="已锁定，自动清理将跳过此快照。" if locked else "已解除锁定。")
            except Exception as error:
                messagebox.showerror("锁定快照", str(error), parent=self.root)

        def health(self):
            def report(results):
                self.health_results = results
                self.snapshot_ids = None
                self.refresh()
                failures = [(key, msg) for key, msg in results.items() if msg]
                title = f"已检查 {len(results)} 份快照，异常 {len(failures)} 份"
                win, body, actions = self.dialog("备份健康检查", title)
                self.label(body, "已检查文件清单、SHA-256 和地图数据库。异常快照不会自动修复或删除。",
                           size=9, color=muted).pack(anchor="w", pady=(0, 8))
                from tkinter.scrolledtext import ScrolledText
                box = ScrolledText(body, width=71, height=14, font=(font, 9), relief="flat", bg=background, wrap="word")
                box.pack(fill="both", expand=True)
                for key, msg in sorted(results.items(), key=lambda item: not bool(item[1])):
                    box.insert("end", ("异常   " if msg else "通过   ") + key + ("\n    " + msg if msg else "") + "\n",
                               "bad" if msg else "ok")
                box.tag_configure("bad", foreground="#ac4136")
                box.tag_configure("ok", foreground=hover)
                box.configure(state="disabled")
                ttk.Button(actions, text="完成", style="Primary.TButton", command=win.destroy).pack(side="right")
                self.present(win)
                return title
            self.start_operation(lambda: saves.health(saves.ARCHIVE), "正在校验所有备份…", report)

        def restore_options(self, path, info, name, riding, repair):
            try:
                current = saves.active_mods(saves.SAVED)
            except (ValueError, OSError) as error:
                messagebox.showerror("读取配置失败", str(error), parent=self.root)
                return
            target = info.get("mods")
            win, body, actions = self.dialog("选择回档范围", saves.map_label(name) + "   ·   备份 " + time_label(info))
            world_note = f"地图写盘 {saves.world_write_time(info, name)}。生物位置随地图恢复。"
            if riding:
                world_note += "\n" + riding
            if repair:
                world_note += f"\n{repair.count} 只麒麟离装置超过两倍作用半径，仍在拴绳名单中。进图时可能被拉回。"
            warning = self.label(body, world_note, size=9, color="#96501e")
            warning.configure(wraplength=535)
            warning.pack(anchor="w", pady=(0, 8))
            choices = {}
            labels = {"world": "地图、建筑和生物", "profile": "角色与本地档案",
                      "shared": "共享存档与 Mod 数据", "mods": "启用的 Mod 和顺序"}
            grid = tk.Frame(body, bg=card)
            grid.pack(fill="x")
            for i, (key, label) in enumerate(labels.items()):
                choice = choices[key] = tk.BooleanVar(win, key != "mods" or target is not None)
                button = ttk.Checkbutton(grid, text=label, variable=choice, style="Policy.TCheckbutton")
                button.grid(row=i//2, column=i%2, sticky="w", padx=(0, 30), pady=5)
                if key == "mods" and target is None:
                    button.state(["disabled"])
            release = tk.BooleanVar(win, False)
            if repair:
                option = ttk.Checkbutton(grid, text="仅在本次恢复的地图副本中解除这些麒麟的拴绳（实验性）",
                                         variable=release, style="Policy.TCheckbutton")
                option.grid(row=2, column=0, columnspan=2, sticky="w", pady=5)

                def sync_option(*_):
                    if not choices["world"].get():
                        release.set(False)
                        option.state(["disabled"])
                    else:
                        option.state(["!disabled"])

                choices["world"].trace_add("write", sync_option)
            tk.Frame(body, bg=border, height=1).pack(fill="x", pady=12)
            self.label(body, "Mod 变化", bold=True).pack(anchor="w")
            lines = ["当前    " + (mod_text(current) if current is not None else "未知"),
                     "快照    " + mod_text(target)]
            if current is not None and target is not None:
                added = [m for m in target if m not in current]
                removed = [m for m in current if m not in target]
                reordered = [m for m in current if m in target] != [m for m in target if m in current]
                lines.extend(["新增    " + mod_text(added), "移除    " + mod_text(removed),
                              "共同 Mod 的顺序" + ("发生变化" if reordered else "不变")])
            else:
                lines.append("配置不完整，无法比较增减和顺序。")
            from tkinter.scrolledtext import ScrolledText
            diff = ScrolledText(body, width=66, height=6, font=(font, 9), wrap="word", relief="flat",
                                foreground=text, background=background, padx=9, pady=7)
            diff.pack(fill="x", pady=(8, 12))
            diff.insert("end", "\n".join(lines))
            diff.configure(state="disabled")
            note = self.label(body, "共享数据会影响其他地图。只恢复部分文件可能造成角色、物品或建筑归属不一致。"
                              "角色选项包括独立的 .arkprofile 文件和 LocalProfiles，地图数据库内部的角色记录随地图恢复。"
                              "本工具不会安装 Mod。", size=9, color="#96501e")
            note.configure(wraplength=535)
            note.pack(anchor="w")

            def confirm():
                selected = [k for k, var in choices.items() if var.get()]
                if not selected:
                    return
                chosen_repair = repair if release.get() and "world" in selected else None
                detail = world_note if "world" in selected else ""
                if chosen_repair:
                    detail += f"\n将清除 {chosen_repair.count} 只麒麟的远程拴绳引用，保留原快照。"
                if not messagebox.askyesno("确认回档",
                        f"{saves.map_label(name)}  ·  备份 {time_label(info)}\n\n" +
                        "、".join(labels[k] for k in selected) +
                        ("\n\n" + detail if detail else "") +
                        "\n\n请先退出游戏。确认后将先备份当前进度，再替换勾选的内容。",
                        parent=win, icon="warning", default="no"):
                    return
                win.destroy()
                def restore_selected():
                    return saves.restore_snapshot(saves.SAVED, saves.ARCHIVE, path, name, selected,
                                                  leash_repair=chosen_repair)

                done = "已回档，操作前的进度已备份。"
                if chosen_repair:
                    done += f"已解除 {chosen_repair.count} 只麒麟的远程拴绳。"
                self.start_operation(restore_selected, "正在验证快照并备份当前进度…", lambda _: done)
            ttk.Button(actions, text="下一步 · 确认回档", style="Primary.TButton", command=confirm).pack(side="right")
            ttk.Button(actions, text="取消", command=win.destroy).pack(side="right", padx=9)
            self.present(win)

        def settings(self):
            if self.future is not None:
                return
            from tkinter import filedialog
            import webbrowser
            win, body, actions = self.dialog("设置与更新", "ARK Save Manager  ·  v" + runtime.VERSION)
            game = tk.StringVar(win, str(saves.SAVED.parent.parent))
            archive = tk.StringVar(win, str(saves.ARCHIVE))
            for label, var in (("游戏根目录", game), ("备份目录", archive)):
                line = tk.Frame(body, bg=card)
                line.pack(fill="x", pady=4)
                self.label(line, label, 9, True).pack(side="left", padx=(0, 10))
                def browse(value=var):
                    new = filedialog.askdirectory(parent=win, initialdir=value.get())
                    if new:
                        value.set(new)
                ttk.Button(line, text="浏览", style="Choice.TButton", command=browse).pack(side="right")
                ttk.Entry(line, textvariable=var, font=(font, 9), width=59).pack(side="right", padx=8, ipady=4)
            self.label(body, "自动识别 Steam 安装位置。切换备份库不会移动、合并或删除旧文件，各库单独保存策略。",
                       9, color=muted).pack(anchor="w", pady=(4, 10))

            def save():
                try:
                    if not game.get().strip() or not archive.get().strip():
                        raise ValueError("请填写两个目录")
                    runtime.configure(game.get(), archive.get())
                    saves.SAVED, saves.ARCHIVE = runtime.locations()
                    self.snapshots, self.health_results, self.snapshot_ids = {}, {}, None
                    self.read_policy()
                    self.refresh()
                    self.location.configure(text=f"v{runtime.VERSION}   ·   {saves.ARCHIVE.drive} 备份库")
                    logging.basicConfig(filename=saves.ARCHIVE / "backup.log", encoding="utf-8", level=logging.INFO,
                                        format="%(asctime)s %(levelname)s %(message)s", force=True)
                    self.status.configure(text="已保存目录，旧文件留在原位置。")
                    win.destroy()
                except Exception as error:
                    messagebox.showerror("保存失败", str(error), parent=win)

            def background_job(job, title):
                result = self.pool.submit(job)
                status.configure(text="正在处理…")
                for item in controls:
                    item.state(["disabled"])
                def check():
                    if not result.done():
                        win.after(160, check)
                        return
                    for item in controls:
                        item.state(["!disabled"])
                    try:
                        status.configure(text=result.result() or title)
                        self.task_status()
                    except Exception as error:
                        status.configure(text="操作未完成")
                        messagebox.showerror(title, str(error), parent=win)
                check()

            def tasks(action):
                if not (saves.SAVED.parent.parent / runtime.GAME).exists():
                    messagebox.showwarning("请先保存目录", "请先选择有效的游戏目录并保存。", parent=win)
                    return
                if action == "enable" and not messagebox.askyesno("配置 Windows 计划任务",
                        "为当前用户创建或更新每 5 分钟备份及登录监视任务？游戏退出后也会检查一次。",
                        parent=win):
                    return
                background_job(runtime.enable_and_verify if action == "enable" else lambda: runtime.task_action(action),
                               "已启用自动备份与游戏联动" if action == "enable" else "已停用两个任务")

            tk.Frame(body, bg=border, height=1).pack(fill="x", pady=8)
            self.label(body, "自动备份与随游戏启动", bold=True).pack(anchor="w", pady=(5, 3))
            detail = self.label(body, self.task_detail, 9, color=muted)
            detail.pack(anchor="w", pady=(0, 8))

            def status_tick():
                detail.configure(text=self.task_detail)
                win.after(500, status_tick)
            status_tick()
            bar = tk.Frame(body, bg=card)
            bar.pack(fill="x")
            controls = []
            for label, job in (("一键启用", lambda: tasks("enable")), ("停用", lambda: tasks("disable")),
                               ("检查更新", lambda: background_job(runtime.update_status, "检查更新")),
                               ("发布说明", lambda: webbrowser.open(runtime.URL + "/releases"))):
                btn = ttk.Button(bar, text=label, command=job, style="Choice.TButton")
                btn.pack(side="left", padx=(0, 7))
                controls.append(btn)
            status = self.label(body, "任务和更新按钮立即生效，目录变更需要保存。", 9, color=hover)
            status.pack(anchor="w", pady=(11, 1))
            ttk.Button(actions, text="保存目录", style="Primary.TButton", command=save).pack(side="right")
            ttk.Button(actions, text="关闭", command=win.destroy).pack(side="right", padx=9)
            self.present(win)

        def edit_policy(self):
            if self.future is not None:
                return
            self.refresh()
            self.read_policy()
            saved = self.policy or saves.Retention()
            win = tk.Toplevel(self.root, bg=background)
            win.withdraw()
            win.title("备份保留策略")
            win.transient(self.root)
            win.resizable(False, False)
            win.columnconfigure(0, minsize=705)
            mode = tk.StringVar(win, saved.mode)
            limited = tk.BooleanVar(win, bool(saved.rescue))
            fields, spins = {}, {}
            buttons = {}
            groups = {}
            plan = []

            header = tk.Frame(win, bg=background)
            header.grid(row=0, column=0, sticky="ew", padx=22, pady=(15, 11))
            self.label(header, "备份保留策略", 16, True, surface=background).pack(side="left")
            self.label(header, "所有地图适用  /  每张地图单独计算", 9, color=muted, surface=background).pack(side="right")

            options = tk.Frame(win, bg=card, padx=16, pady=13, highlightbackground=border, highlightthickness=1)
            options.grid(row=1, column=0, sticky="ew", padx=20)
            options.columnconfigure(0, weight=1)
            tabs = tk.Frame(options, bg=card)
            tabs.grid(row=0, column=0, sticky="ew")
            self.label(tabs, "自动备份", bold=True).pack(side="left", padx=(0, 13))
            for key, label in saves.MODES.items():
                button = ttk.Button(tabs, text=label, command=lambda k=key: select(k))
                button.pack(side="left", expand=True, fill="x", padx=(4, 0))
                buttons[key] = button

            def row(parent, *parts):
                for part in parts:
                    if isinstance(part, tuple):
                        key, value = part
                        var = fields[key] = tk.StringVar(win, str(value))
                        spin = spins[key] = ttk.Spinbox(parent, from_=0 if key.endswith("_gib") else 1, to=9999, textvariable=var, width=5,
                                           font=(font, 10), justify="center")
                        spin.pack(side="left", padx=6)
                        var.trace_add("write", preview)
                    else:
                        self.label(parent, part, 9, color=muted).pack(side="left")

            def select(key):
                mode.set(key)
                for k, button in buttons.items():
                    button.configure(style="Chosen.TButton" if k == key else "Choice.TButton")
                    if k == key:
                        groups[k].grid()
                    else:
                        groups[k].grid_remove()
                preview()

            def values():
                data = {"mode": mode.get()}
                keys = {"all": (), "count": ("count",), "days": ("days",),
                        "tiered": ("full_hours", "hourly_hours", "daily_days")}[mode.get()]
                for key in (*keys, "rescue", "limit_gib", "min_free_gib"):
                    if key in ("limit_gib", "min_free_gib") and fields[key].get().strip() == "0":
                        data[key] = 0
                        continue
                    if key == "rescue" and not limited.get():
                        data[key] = 0
                        continue
                    number = fields[key].get().strip()
                    if not number.isdecimal() or len(number) > 4 or int(number) < 1:
                        raise ValueError("请输入 1 到 9999 之间的整数")
                    data[key] = int(number)
                return replace(saved, **data)

            def preview(*args):
                spins["rescue"].configure(state="normal" if limited.get() else "disabled")
                tree.delete(*tree.get_children())
                apply_button.configure(state="disabled")
                try:
                    policy = values()
                    if policy.limit_gib and not sizes.done():
                        raise ValueError("正在统计备份库容量…")
                    if policy.limit_gib and sizes.exception():
                        raise ValueError("容量不可用，请重新打开预览")
                    plan[:] = saves.retention_plan(entries.items(), policy, time.time(),
                                                   sizes=sizes.result() if policy.limit_gib else None)
                except (ValueError, KeyError, TypeError, OverflowError, OSError) as error:
                    summary.configure(text=str(error), fg="#ad4535")
                    estimate.configure(text="")
                    return
                for path in plan:
                    info = entries[path]
                    tree.insert("", "end", values=(saves.map_label(info["map"]), time_label(info),
                                                   saves.SNAPSHOT_LABELS[path.name.split("-", 3)[3]]))
                if not plan:
                    tree.insert("", "end", values=("暂无待清理备份", "", ""))
                summary.configure(text=f"清理预览  ·  {len(plan)} 份", fg=text)
                update_size()
                apply_button.configure(state="normal")

            def apply():
                policy = values()
                if policy.enabled:
                    self.refresh()
                    if self.snapshot_ids != opened_ids:
                        messagebox.showinfo("备份记录有更新", "已重新加载备份列表，请核对最新预览后再保存。", parent=win)
                        refresh_entries()
                        return
                    preview()
                    if apply_button.instate(["disabled"]):
                        return
                    rescue = f"保留最近 {policy.rescue} 份" if policy.rescue else "全部保留"
                    msg = (f"各地图分别执行以下策略。\n\n{policy.description()}。\n回档前备份{rescue}。\n\n"
                           f"当前预览共 {len(plan)} 份。保存时不会删除文件。各地图下次自动备份通过校验后，"
                           "将按当时的记录重新计算并永久删除过期备份。是否启用？")
                    if policy.limit_gib:
                        msg += f"\n\n容量目标 {policy.limit_gib} GiB，优先保护锁定和手动备份。"
                    if not messagebox.askyesno("启用自动清理", msg, parent=win, icon="warning", default="no"):
                        return
                try:
                    saves.save_policy(saves.ARCHIVE, policy)
                except OSError as error:
                    messagebox.showerror("无法保存策略", str(error), parent=win)
                    return
                self.read_policy()
                self.status.configure(text="保留策略已保存。" if policy.enabled else "自动清理已关闭。")
                win.destroy()

            for key in saves.MODES:
                group = groups[key] = tk.Frame(options, bg=card)
                group.grid(row=1, column=0, sticky="nsew", pady=(12, 10))
            options.rowconfigure(1, minsize=48)
            row(groups["all"], "一直保留所有自动备份，不限制数量和天数。")
            row(groups["count"], "每张地图保留最近", ("count", saved.count), "份自动备份")
            row(groups["days"], "保留最近", ("days", saved.days), "天内的自动备份，每张地图至少留一份")
            row(groups["tiered"], "最近", ("full_hours", saved.full_hours), "小时全留，至",
                ("hourly_hours", saved.hourly_hours), "小时每小时留一份，至",
                ("daily_days", saved.daily_days), "天每天留一份")
            tk.Frame(options, bg=border, height=1).grid(row=2, column=0, sticky="ew")
            rescue = tk.Frame(options, bg=card)
            rescue.grid(row=3, column=0, sticky="ew", pady=(10, 0))
            self.label(rescue, "回档前备份", bold=True).pack(side="left", padx=(0, 15))
            ttk.Checkbutton(rescue, text="仅保留最近", variable=limited, style="Policy.TCheckbutton",
                            command=preview).pack(side="left")
            row(rescue, ("rescue", saved.rescue or 3), "份    未勾选时全部保留")

            storage = tk.Frame(options, bg=card)
            storage.grid(row=4, column=0, sticky="ew", pady=(10, 0))
            row(storage, "备份库目标", ("limit_gib", saved.limit_gib), "GiB     磁盘预留",
                ("min_free_gib", saved.min_free_gib), "GiB     0 表示不限制，锁定的快照始终保留")
            panel = tk.Frame(win, bg=card, padx=16, pady=12, highlightbackground=border, highlightthickness=1)
            panel.grid(row=2, column=0, sticky="ew", padx=20, pady=(11, 0))
            bar = tk.Frame(panel, bg=card)
            bar.pack(fill="x", pady=(0, 9))
            summary = self.label(bar, "", bold=True)
            summary.pack(side="left")
            estimate = self.label(bar, "", 9, color=accent)
            estimate.pack(side="right")
            rows = tk.Frame(panel, bg=card)
            rows.pack(fill="x")
            tree = ttk.Treeview(rows, columns=("map", "time", "kind"), show="headings", height=3)
            for key, title, width in (("map", "地图", 150), ("time", "备份时间", 200), ("kind", "来源", 90)):
                tree.heading(key, text=title, anchor="w")
                tree.column(key, width=width, anchor="w")
            scroll = ttk.Scrollbar(rows, style="Timeline.Vertical.TScrollbar", command=tree.yview)
            tree.configure(yscrollcommand=scroll.set)
            tree.pack(side="left", fill="x", expand=True)
            scroll.pack(side="right", fill="y")
            self.label(panel, "手动备份和旧版多地图备份始终保留。自动备份和回档前备份各自至少保留最新一份。",
                       9, color=muted).pack(anchor="w", pady=(9, 0))
            actions = tk.Frame(win, bg=background)
            actions.grid(row=3, column=0, sticky="ew", padx=20, pady=(13, 16))
            self.label(actions, "保存时不删除，各地图下次自动备份校验成功后执行。", 9, color=muted,
                       surface=background).pack(side="left")
            apply_button = ttk.Button(actions, text="保存策略", style="Primary.TButton", command=apply)
            apply_button.pack(side="right")
            ttk.Button(actions, text="取消", command=win.destroy).pack(side="right", padx=8)

            # Count an NTFS file once and only reclaim it when every link is in the plan.
            def update_size():
                if not sizes.done():
                    estimate.configure(text="正在统计空间…")
                elif sizes.exception():
                    estimate.configure(text="空间统计暂不可用")
                else:
                    candidates = set(plan)
                    total = sum(size for _, size, _ in sizes.result())
                    freed = sum(size for links, size, paths in sizes.result()
                                if len(paths) == links and candidates.issuperset(paths))
                    estimate.configure(text=f"共 {total / 2**20:,.1f} MiB   ·   预计释放 {freed / 2**20:,.1f} MiB")

            def poll():
                if sizes.done():
                    preview()
                else:
                    win.after(100, poll)

            def refresh_entries():
                nonlocal entries, opened_ids, sizes
                entries = {p: info for p, info, _, _ in self.snapshots.values()}
                opened_ids = self.snapshot_ids
                sizes = self.pool.submit(saves.measure, tuple(entries))
                select(mode.get())
                poll()

            entries = opened_ids = sizes = None
            refresh_entries()
            win.bind("<Escape>", lambda event: win.destroy())
            win.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_reqwidth()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_reqheight()) // 2
            win.geometry(f"+{max(0, x)}+{max(0, y)}")
            win.deiconify()
            win.grab_set()
            win.focus_set()

        def update_scrollbar(self, first, last):
            if float(first) == 0 and float(last) == 1:
                self.scrollbar.pack_forget()
            elif not self.scrollbar.winfo_manager():
                self.scrollbar.pack(side="right", fill="y", before=self.tree)
            self.scrollbar.set(first, last)

        def refresh(self, preferred=None):
            paths = saves.snapshots(saves.ARCHIVE)
            ids = tuple(path.name for path in paths)
            changed = ids != self.snapshot_ids
            if changed:
                entries = {}
                for path in paths:
                    try:
                        info = self.snapshots[path.name][1] if path.name in self.snapshots else saves.manifest(path)
                        maps = saves.snapshot_maps(info)
                        time_label(info)
                    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                        logging.warning("无法读取快照 %s：%s", path.name, error)
                        continue
                    kind = saves.SNAPSHOT_LABELS.get(path.name.split("-", 3)[-1], "备份")
                    entries[path.name] = (path, info, maps, kind)
                self.snapshots = entries
                self.snapshot_ids = ids

            detected, playing = saves.detected_map(saves.SAVED)
            recent = detected or saves.last_configured_map(saves.SAVED)
            known = {name for _, _, maps, _ in self.snapshots.values() for name in maps}
            if recent:
                known.add(recent)

            previous_map = self.browsing_map
            if preferred in self.snapshots:
                self.browsing_map = self.snapshots[preferred][1].get("map", self.browsing_map)
            elif self.browsing_map not in known or (recent != self.last_map and self.browsing_map == self.last_map):
                self.browsing_map = recent or min(known, default=None)
            self.last_map = recent
            self.playing = playing
            maps = sorted(known, key=saves.map_label)
            if self.maps != maps:
                self.maps = maps
                self.map_picker.delete(*self.map_picker.get_children())
                for name in maps:
                    self.map_picker.insert("", "end", iid=name, values=("  " + saves.map_label(name),))
            if self.browsing_map in maps and self.map_picker.selection() != (self.browsing_map,):
                self.map_picker.selection_set(self.browsing_map)
                self.map_picker.see(self.browsing_map)
            if changed or previous_map != self.browsing_map or preferred:
                self.populate(preferred)
            self.show_details()
            try:
                auto = saves.read_json(runtime.HOME / "auto-status.json")
                if auto.get("failures", 0):
                    self.status.configure(text=f"自动备份失败 {auto['failures']} 次 · {auto.get('error','')[:44]}", fg="#ad4535")
                elif self.status.cget("fg") == "#ad4535":
                    self.status.configure(text="自动备份已恢复", fg=muted)
            except (OSError, ValueError, AttributeError, TypeError):
                pass

        def select_map(self, event=None):
            selected = self.map_picker.selection()
            if selected and selected[0] != self.browsing_map:
                self.browsing_map = selected[0]
                self.populate()
                self.show_details()

        def populate(self, preferred=None):
            self.heading.configure(text=saves.map_label(self.browsing_map) if self.browsing_map else "备份记录")
            selected = preferred or next(iter(self.tree.selection()), None)
            self.tree.delete(*self.tree.get_children())
            visible = []
            earliest = {}
            self.same_world.clear()
            for identifier, (_, info, maps, _) in reversed(self.snapshots.items()):
                if self.browsing_map not in maps:
                    continue
                key = saves.world_file(info, self.browsing_map)
                if key and not any(key + suffix in info["files"] for suffix in saves.SIDECARS):
                    first = earliest.setdefault(info["files"][key], identifier)
                    if first != identifier:
                        self.same_world[identifier] = first
            for identifier, (_, info, maps, kind) in self.snapshots.items():
                if self.browsing_map not in maps:
                    continue
                label = ("异常" if self.health_results.get(identifier) else
                         "已锁定" if saves.pinned(self.snapshots[identifier][0]) else kind)
                when = time_label(info)
                stamp = saves.world_write_time(info, self.browsing_map)
                written = stamp
                if stamp != "未知":
                    written = stamp[11:] if stamp[:10] == when[:10] else stamp[:10]
                self.tree.insert("", "end", iid=identifier, values=(when, written, label),
                                 tags=("alternate",) if len(visible) % 2 else ())
                visible.append(identifier)
            self.count.configure(text=f"{len(visible)} 份快照")
            if visible:
                if selected in visible or not selected or selected in self.snapshots:
                    selected = selected if selected in visible else visible[0]
                    self.tree.selection_set(selected)
                    self.tree.see(selected)
            if selected and selected not in visible and selected not in self.snapshots:
                self.status.configure(text="所选快照已移除，请重新选择。")
                return
            self.status.configure(text="就绪" if visible else "这张地图还没有备份。")

        def periodic_refresh(self):
            if self.future is None:
                try:
                    self.refresh()
                except OSError as error:
                    self.status.configure(text=f"暂时无法读取备份目录：{error}")
            self.root.after(15000, self.periodic_refresh)

        def selected(self):
            return self.snapshots.get(next(iter(self.tree.selection()), ""))

        def show_details(self, event=None):
            activity = "最近写入的地图" if self.playing else "上次游玩的地图"
            if self.last_map and self.last_map != self.browsing_map:
                activity += "  " + saves.map_label(self.last_map)
            self.map_activity.configure(text=activity if self.last_map else "等待游戏写入存档")
            selected = self.selected()
            if selected:
                _, info, _, kind = selected
                stamp = saves.world_write_time(info, self.browsing_map)
                self.selected_date.configure(text="地图写盘  " + stamp[:10])
                self.selected_time.configure(text=stamp[11:] or "—")
                count = len(saves.files_for_map(info["files"], self.browsing_map))
                summary = f"{kind}备份  {time_label(info)}"
                first = self.same_world.get(selected[0].name)
                if first:
                    summary += "\n相同地图存档  " + time_label(self.snapshots[first][1])
                self.selected_summary.configure(text=summary)
                self.selected_maps.configure(text=f"{saves.map_label(self.browsing_map)} 地图、共用角色和 Mod 存档 · {count} 个文件")
                self.selected_mods.configure(text=mod_text(info["mods"]))
                self.pin_button.configure(text="解锁" if saves.pinned(selected[0]) else "锁定")
                if self.health_results.get(selected[0].name):
                    self.selected_summary.configure(text="校验异常 · 已禁止回档", fg="#ad4535")
                else:
                    self.selected_summary.configure(fg=muted)
            else:
                self.selected_time.configure(text="—")
                for label in (self.selected_date, self.selected_summary, self.selected_maps, self.selected_mods):
                    label.configure(text="")
            self.pin_button.configure(state="normal" if selected and self.future is None else "disabled")
            pending = (saves.SAVED / saves.PENDING).exists()
            self.restore_button.configure(text="处理未完成的回档" if pending else "恢复所选备份",
                                          state="normal" if (pending or (selected and not self.health_results.get(selected[0].name))) and self.future is None else "disabled")
            self.backup_button.configure(state="normal" if self.future is None and not pending else "disabled")
            self.policy_button.configure(state="normal" if self.future is None else "disabled")
            if pending and self.future is None:
                self.status.configure(text="发现未完成的回档。请先退出方舟，再点「处理未完成的回档」。")

        def start_operation(self, action, status, success, select_result=False):
            if self.future is not None:
                return
            self.future = self.pool.submit(action)
            self.status.configure(text=status)
            self.show_details()
            self.root.after(80, self.finish_operation, success, select_result)

        def finish_operation(self, success, select_result):
            if not self.future.done():
                self.root.after(80, self.finish_operation, success, select_result)
                return
            future, self.future = self.future, None
            try:
                result = future.result()
                self.refresh(preferred=result.name if result and select_result else None)
                self.status.configure(text=success(result))
            except Exception as error:
                self.show_details()
                logging.exception("%s", error)
                self.status.configure(text="操作未完成。")
                messagebox.showerror(TITLE, str(error), parent=self.root)

        def backup(self):
            self.start_operation(lambda: saves.backup_with_retry(saves.SAVED, saves.ARCHIVE, "manual"),
                                 "正在备份…", lambda _: "备份完成。", select_result=True)

        def restore(self):
            if (saves.SAVED / saves.PENDING).exists():
                def recover():
                    with saves.archive_lock(saves.ARCHIVE):
                        saves.recover_restore(saves.SAVED)

                self.start_operation(recover, "正在撤销未完成的回档…", lambda _: "已恢复到上次回档前的状态。")
                return
            selected = self.selected()
            if selected is None:
                return
            path, info, _, _ = selected
            name = self.browsing_map

            def inspect_world():
                repair = saves.leash_preview(path, info, name)
                riding = saves.riding_notice(path, info, name)
                return riding, repair

            def show_options(result):
                self.restore_options(path, info, name, *result)
                return "就绪"

            self.start_operation(inspect_world, "正在读取地图拴绳和骑乘记录…", show_options)

        def open_folder(self):
            try:
                os.startfile(saves.ARCHIVE)
            except OSError as error:
                messagebox.showerror(TITLE, str(error), parent=self.root)

        def close(self):
            if self.future is not None:
                self.status.configure(text="操作正在进行，完成后即可关闭窗口。")
                return
            self.pool.shutdown(wait=False)
            self.root.destroy()

    try:
        with contextlib.suppress(OSError):
            saves.ARCHIVE.mkdir(parents=True, exist_ok=True)
            logging.basicConfig(filename=saves.ARCHIVE / "backup.log", encoding="utf-8", level=logging.INFO,
                                format="%(asctime)s %(levelname)s %(message)s")
        root = tk.Tk()
        with contextlib.suppress(tk.TclError):
            root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72)
        manager = SaveManager(root)
        if not (saves.SAVED.parent.parent / runtime.GAME).is_file() or not saves.ARCHIVE.is_dir():
            manager.status.configure(text="请在设置中选择有效的游戏和备份目录。")
            if not minimized:
                root.after(200, manager.settings)
        elif not saves.SAVED.is_dir():
            manager.status.configure(text="请先进入单机地图并保存，管理器会自动识别存档。")
        if minimized:
            root.iconify()
        elif "--retention" in sys.argv:
            root.after(200, manager.edit_policy)
        root.after(150, lambda: logging.info("存档窗口启动，窗口状态 %s", root.state()))
        root.mainloop()
    finally:
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    if "--auto" in sys.argv or "--exit-backup" in sys.argv:
        import ark_save_backup as saves
        sys.exit(saves.run_auto("exit" if "--exit-backup" in sys.argv else "auto"))
    if "--watch" in sys.argv:
        watch_game()
    else:
        show_gui("--minimized" in sys.argv)
