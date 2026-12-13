import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path
import sys


TITLE = "方舟存档管理"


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

    def game_is_open():
        snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = ProcessEntry()
            entry.size = ctypes.sizeof(entry)
            more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
            while more:
                if entry.name.lower() in game_names:
                    return True
                more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
            return False
        finally:
            kernel.CloseHandle(snapshot)

    script = Path(__file__).resolve()
    was_open = False
    while True:
        is_open = game_is_open()
        if is_open and not was_open:
            subprocess.Popen([sys.executable, "-B", "-X", "utf8", str(script), "--minimized"],
                             cwd=script.parent, creationflags=subprocess.CREATE_NO_WINDOW)
        was_open = is_open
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
            self.root.geometry("1030x598")
            self.root.minsize(870, 520)
            self.root.configure(bg=background)
            self.root.protocol("WM_DELETE_WINDOW", self.close)
            self.root.columnconfigure(1, weight=1)
            self.root.rowconfigure(0, weight=1)
            self.snapshots = {}
            self.snapshot_ids = None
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
            self.label(task_summary, "需配置 Windows 计划任务", size=8, color=rail_muted, surface="#20314a").pack(anchor="w", padx=12, pady=(0, 9))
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
            self.tree = ttk.Treeview(rows, columns=("when", "kind"), show="headings", selectmode="browse", height=7)
            for key, title, width in (("when", "备份时间", 181), ("kind", "来源", 77)):
                self.tree.heading(key, text=title, anchor="w")
                self.tree.column(key, width=width, minwidth=55, stretch=key == "when", anchor="w")
            self.tree.tag_configure("alternate", background="#f7f9fc")
            self.scrollbar = ttk.Scrollbar(rows, orient="vertical", style="Timeline.Vertical.TScrollbar", command=self.tree.yview)
            self.tree.configure(yscrollcommand=self.update_scrollbar)
            self.tree.pack(side="left", fill="both", expand=True)
            self.tree.bind("<<TreeviewSelect>>", self.show_details)

            details = Panel(body)
            details.grid(row=0, column=1, sticky="nsew")
            self.restore_button = ttk.Button(details.content, text="回档到所选时间点", style="Restore.TButton", command=self.restore)
            self.restore_button.pack(side="bottom", fill="x", pady=(10, 1))
            fields = tk.Frame(details.content, bg=card)
            fields.pack(fill="both", expand=True)
            self.label(fields, "快照详情", size=13, bold=True).pack(anchor="w")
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
            self.label(footer, f"备份位置  {saves.ARCHIVE.drive}",
                       size=9, color=muted, surface=background).pack(side="right")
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
                                             ("仅清理回档前备份" if self.policy.mode == "all" else
                                              "自动清理 · " + saves.MODES[self.policy.mode]))
            except (ValueError, OSError, TypeError):
                self.policy = None
                self.policy_status.configure(text="策略异常 · 暂停清理")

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
            win.columnconfigure(0, minsize=640)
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
                        spin = spins[key] = ttk.Spinbox(parent, from_=1, to=9999, textvariable=var, width=5,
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
                for key in (*keys, "rescue"):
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
                    plan[:] = saves.retention_plan(entries.items(), policy, time.time())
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
            tree = ttk.Treeview(rows, columns=("map", "time", "kind"), show="headings", height=4)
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
            self.label(actions, "保存时不删除，下次各地图自动备份校验成功后执行。", 9, color=muted,
                       surface=background).pack(side="left")
            apply_button = ttk.Button(actions, text="保存策略", style="Primary.TButton", command=apply)
            apply_button.pack(side="right")
            ttk.Button(actions, text="取消", command=win.destroy).pack(side="right", padx=8)

            # Count an NTFS file once and only reclaim it when every link is in the plan.
            def measure(paths_to_scan):
                result = {}
                for path in paths_to_scan:
                    for item in path.rglob("*"):
                        if item.is_file() and not item.is_symlink():
                            stat = item.stat()
                            links, size, paths = result.setdefault((stat.st_dev, stat.st_ino),
                                                                   (stat.st_nlink, stat.st_size, []))
                            paths.append(path)
                return list(result.values())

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
                    if not apply_button.instate(["disabled"]):
                        update_size()
                else:
                    win.after(100, poll)

            def refresh_entries():
                nonlocal entries, opened_ids, sizes
                entries = {p: info for p, info, _, _ in self.snapshots.values()}
                opened_ids = self.snapshot_ids
                sizes = self.pool.submit(measure, tuple(entries))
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
                        info = self.snapshots[path.name][1] if path.name in self.snapshots else saves.read_json(path / "snapshot.json")
                        maps = saves.snapshot_maps(info)
                        time_label(info)
                    except (ValueError, OSError, KeyError, TypeError) as error:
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
            for identifier, (_, info, maps, kind) in self.snapshots.items():
                if self.browsing_map not in maps:
                    continue
                self.tree.insert("", "end", iid=identifier, values=(time_label(info), kind),
                                 tags=("alternate",) if len(visible) % 2 else ())
                visible.append(identifier)
            self.count.configure(text=f"{len(visible)} 份快照")
            if visible:
                selected = selected if selected in visible else visible[0]
                self.tree.selection_set(selected)
                self.tree.see(selected)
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
                date, clock = time_label(info).split()
                self.selected_date.configure(text=date)
                self.selected_time.configure(text=clock)
                count = len(saves.files_for_map(info["files"], self.browsing_map))
                self.selected_summary.configure(text=f"{kind}备份 · {count} 个文件")
                self.selected_maps.configure(text=f"{saves.map_label(self.browsing_map)} 地图、共用角色和 Mod 存档")
                self.selected_mods.configure(text="、".join(info["mods"]) or "无")
            else:
                self.selected_time.configure(text="—")
                for label in (self.selected_date, self.selected_summary, self.selected_maps, self.selected_mods):
                    label.configure(text="")
            pending = (saves.SAVED / saves.PENDING).exists()
            self.restore_button.configure(text="处理未完成的回档" if pending else "回档到所选时间点",
                                          state="normal" if (selected or pending) and self.future is None else "disabled")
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
            message = (f"将 {saves.map_label(name)} 恢复到 {time_label(info)}。\n\n"
                       "共用角色和 Mod 存档也会恢复到这一时间点。请先退出方舟。确认后会先备份当前进度。")
            if messagebox.askyesno("确认回档", message, icon="warning", parent=self.root, default="no"):
                self.start_operation(lambda: saves.restore_snapshot(saves.SAVED, saves.ARCHIVE, path, name),
                                     "正在校验快照并备份当前进度…", lambda _: "回档完成，回档前的进度也已备份。")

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
        saves.ARCHIVE.mkdir(parents=True, exist_ok=True)
        logging.basicConfig(filename=saves.ARCHIVE / "backup.log", encoding="utf-8", level=logging.INFO,
                            format="%(asctime)s %(levelname)s %(message)s")
        root = tk.Tk()
        with contextlib.suppress(tk.TclError):
            root.tk.call("tk", "scaling", root.winfo_fpixels("1i") / 72)
        manager = SaveManager(root)
        if minimized:
            root.iconify()
        elif "--retention" in sys.argv:
            root.after(200, manager.edit_policy)
        root.after(150, lambda: logging.info("存档窗口启动，窗口状态 %s", root.state()))
        root.mainloop()
    finally:
        kernel.CloseHandle(mutex)


if __name__ == "__main__":
    if "--watch" in sys.argv:
        watch_game()
    else:
        show_gui("--minimized" in sys.argv)
