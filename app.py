import queue
import shutil
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from duplicates import export_report, groups_for, plan, read_export
from pass_live import LiveError, PassCLI
from diagnostic_log import LOG_PATH, event as log_event
from app_resources import resource_dir

HERE = resource_dir(__file__)
APP_VERSION = "1.2.0"
COLUMNS = ("selection", "title", "vault", "passkey", "email", "user", "hosts")
LABELS = ("選択", "ログイン項目", "保管庫 / 参照元", "パスキー", "メール", "ユーザー名", "ホスト")
WIDTHS = (105, 145, 140, 65, 160, 100, 230)


class App:
    def __init__(self, root, cli_factory=PassCLI):
        self.root = root
        self.cli_factory = cli_factory
        self.mode = ""
        self.groups = {}
        self.all_items = []
        self.choices = {}
        self.visible = []
        self.trash = []
        self.pending_moves = {}
        self.destination_targets = {}
        self.destination_vault_iids = {}
        self.group_keys = []
        self.vaults = {}
        self.can_write = False
        self.can_move = False
        self.can_update = False
        self.busy = False
        self.cancel_event = None
        self.cancellable = False
        self.active_cli = None
        self.results = queue.Queue()
        self.render_generation = 0
        root.title(f"Proton Pass 重複整理 v{APP_VERSION}")
        root.geometry("1210x680")
        root.minsize(820, 490)
        root.configure(background="#f3f5fb")
        root.protocol("WM_DELETE_WINDOW", self.close)
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f3f5fb")
        style.configure("TLabel", background="#f3f5fb", foreground="#20223a")
        style.configure("Treeview", rowheight=31, background="white", fieldbackground="white")
        style.configure("Treeview.Heading", padding=6)
        style.configure("TButton", padding=(10, 6))

        outer = ttk.Frame(root, padding=18)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text=f"Proton Pass 重複整理  v{APP_VERSION}", font=("Yu Gothic UI", 21, "bold")).pack(anchor="w")
        self.status = tk.StringVar(value="ファイルを開くか、公式 CLI にログインしてライブ読込を選びます。")
        ttk.Label(outer, textvariable=self.status, wraplength=795).pack(anchor="w", pady=(4, 12))
        toolbar = ttk.Frame(outer)
        toolbar.pack(fill="x", pady=(0, 12))
        self.open_button = self.button(toolbar, "CSV / JSON / ZIP を開く", self.open_file)
        self.sample_button = self.button(toolbar, "サンプル", lambda: self.load_file(HERE / "sample.csv"))
        self.live_button = self.button(toolbar, "ライブ読込", self.load_live)
        self.trash_button = self.button(toolbar, "ライブのゴミ箱", self.load_trash)
        self.cancel_button = self.button(toolbar, "読込を中止", self.cancel_current)
        self.log_button = self.button(toolbar, "診断ログを保存", self.save_diagnostic_log)
        log_event("app_started", stage="application", version=APP_VERSION)

        pane = ttk.Panedwindow(outer, orient="horizontal")
        pane.pack(fill="both", expand=True)
        group_panel = ttk.Frame(pane, padding=(0, 0, 8, 0))
        detail = ttk.Frame(pane)
        pane.add(group_panel, weight=1)
        pane.add(detail, weight=5)
        sidebar = ttk.Notebook(group_panel)
        sidebar.pack(fill="both", expand=True)
        groups_tab = ttk.Frame(sidebar, padding=(0, 6, 0, 0))
        destinations_tab = ttk.Frame(sidebar, padding=(0, 6, 0, 0))
        self.destinations_tab = destinations_tab
        sidebar.add(groups_tab, text="重複候補")
        sidebar.add(destinations_tab, text="移動先")
        self.sidebar_tabs = sidebar
        groups_panel = ttk.Frame(groups_tab)
        groups_panel.pack(fill="both", expand=True)
        self.group_list = tk.Listbox(groups_panel, width=28, exportselection=False,
                                     font=("Yu Gothic UI", 10), borderwidth=1)
        groups_scroll = ttk.Scrollbar(groups_panel, command=self.group_list.yview)
        self.group_list.configure(yscrollcommand=groups_scroll.set)
        groups_scroll.pack(side="right", fill="y")
        self.group_list.pack(side="left", fill="both", expand=True)
        self.group_list.bind("<<ListboxSelect>>", lambda _: self.render_items())
        ttk.Label(destinations_tab, text="残す行をフォルダへドラッグします。\n移動は最後に適用するまで行われません。",
                  wraplength=220, justify="left").pack(anchor="w", pady=(0, 6))
        dest_panel = ttk.Frame(destinations_tab)
        dest_panel.pack(fill="both", expand=True)
        self.destination_tree = ttk.Treeview(dest_panel, show="tree", selectmode="browse")
        dest_scroll = ttk.Scrollbar(dest_panel, command=self.destination_tree.yview)
        self.destination_tree.configure(yscrollcommand=dest_scroll.set)
        dest_scroll.pack(side="right", fill="y")
        self.destination_tree.pack(side="left", fill="both", expand=True)
        self.destination_tree.bind("<<TreeviewOpen>>", self.destination_opened)
        self.destination_tree.bind("<B1-Motion>", self.destination_drag_over)
        self.destination_tree.bind("<ButtonRelease-1>", self.destination_drop)

        self.caption = tk.StringVar(value="登録可能ドメインとアカウントで比較")
        ttk.Label(detail, textvariable=self.caption, wraplength=760).pack(anchor="w", pady=(0, 5))
        self.table = self.make_table(detail, selectmode="extended")
        self.table.tag_configure("keep", background="#e4f5ee")
        self.table.tag_configure("remove", background="#fde9e5")
        self.table.tag_configure("move-pending", background="#e9e7ff")
        self.table.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())
        self.table.bind("<ButtonPress-1>", self.table_drag_start, add="+")
        self.table.bind("<B1-Motion>", self.table_drag_motion, add="+")
        self.table.bind("<ButtonRelease-1>", self.table_drag_release, add="+")
        self.root.bind_all("<B1-Motion>", self.global_drag_motion, add="+")
        self.root.bind_all("<ButtonRelease-1>", self.global_drag_release, add="+")
        row = ttk.Frame(detail)
        row.pack(fill="x", pady=(8, 0))
        self.keep = self.button(row, "残す", lambda: self.mark("keep"))
        self.remove = self.button(row, "除外候補", lambda: self.mark("remove"))
        self.clear = self.button(row, "保留", lambda: self.mark(""))
        self.move = self.button(row, "移動先を選択…", self.move_dialog)
        self.merge = self.button(row, "URLを統合…", self.merge_dialog)
        self.preview = self.button(row, "プレビュー…", self.preview_plan)
        self.restore = self.button(row, "選んだ項目を復元…", self.preview_restore)
        self.apply_moves_button = self.button(row, "移動を適用 (0)", self.apply_pending_moves)
        self.cancel_moves_button = self.button(row, "移動予定を取消", self.clear_pending_moves)
        self.update_buttons()

    def button(self, parent, text, command):
        button = ttk.Button(parent, text=text, command=command)
        button.pack(side="left", padx=(0, 6))
        return button

    def make_table(self, parent, selectmode):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        table = ttk.Treeview(frame, columns=COLUMNS, show="headings", selectmode=selectmode)
        ybar = ttk.Scrollbar(frame, orient="vertical", command=table.yview)
        xbar = ttk.Scrollbar(frame, orient="horizontal", command=table.xview)
        table.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        for column, label, width in zip(COLUMNS, LABELS, WIDTHS):
            table.heading(column, text=label)
            table.column(column, width=width, minwidth=55, stretch=False)
        table.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        return table

    def selected(self):
        return [self.visible[int(iid)] for iid in self.table.selection()]

    def update_buttons(self):
        selected = self.selected()
        active_view = self.mode in ("offline", "live")
        can_mark = active_view and bool(selected)
        self.apply_moves_button.configure(text=f"移動を適用 ({len(self.pending_moves)})")
        self.remove.configure(text="ゴミ箱候補" if self.mode == "live" else "除外候補")
        for button, enabled in (
            (self.open_button, True), (self.sample_button, True), (self.live_button, True),
            (self.trash_button, True), (self.keep, can_mark), (self.remove, can_mark),
            (self.clear, can_mark), (self.preview, active_view and bool(self.groups)),
            (self.move, self.mode == "live" and self.can_move and len(selected) == 1
             and self.choices.get(selected[0].key) == "keep"),
            (self.merge, self.mode == "live" and self.can_update and len(selected) == 1
             and self.choices.get(selected[0].key) == "keep" and
             self.group_list.curselection() and len(self.groups.get(
                 self.group_keys[self.group_list.curselection()[0]], [])) > 1),
            (self.restore, self.mode == "trash" and self.can_write and bool(selected)),
            (self.apply_moves_button, self.mode == "live" and self.can_move and bool(self.pending_moves)),
            (self.cancel_moves_button, bool(self.pending_moves)),
        ):
            button.configure(state="normal" if enabled and not self.busy else "disabled")
        self.cancel_button.configure(
            state="normal" if self.busy and self.cancellable and
            self.cancel_event and not self.cancel_event.is_set() else "disabled")

    def close(self):
        if self.busy:
            note = "「読込を中止」を押してから閉じてください。" if self.cancellable else "結果が表示されるまでお待ちください。"
            messagebox.showinfo("処理中", note, parent=self.root)
        elif self.pending_moves and not messagebox.askyesno(
                "未適用の移動", "移動予定がありますが、適用せずに終了しますか？",
                parent=self.root):
            return
        else:
            self.root.destroy()

    def confirm_discard_pending_moves(self):
        return messagebox.askyesno(
            "未適用の移動", "読込を切り替えると、現在の移動予定は取り消されます。続けますか？",
            parent=self.root)

    def cancel_current(self):
        if self.cancel_event and self.cancellable:
            self.cancel_event.set()
            log_event("cancel_requested", stage="live-load")
            if self.active_cli:
                self.active_cli.cancel()
            self.status.set("CLI の読み込みを中止しています…")
            self.update_buttons()

    def save_diagnostic_log(self):
        destination = filedialog.asksaveasfilename(
            parent=self.root, title="診断ログを保存", defaultextension=".log",
            initialfile="ProtonPassDuplicateManager-diagnostic.log",
            filetypes=[("診断ログ", "*.log"), ("テキスト", "*.txt")])
        if not destination:
            return
        try:
            if not LOG_PATH.is_file():
                log_event("log_export_requested", stage="diagnostic-log")
            shutil.copyfile(LOG_PATH, destination)
            messagebox.showinfo("診断ログ", "診断ログを保存しました。", parent=self.root)
        except OSError:
            messagebox.showerror("診断ログ", "ログを保存できませんでした。保存先を確認してください。", parent=self.root)

    def background(self, message, job, finished, failed=None, cancellable=False, stage="background"):
        self.busy = True
        self.cancel_event = threading.Event()
        self.cancellable = cancellable
        started = time.monotonic()
        last_message = [message]
        last_elapsed = [-1]
        self.status.set(message)
        self.update_buttons()
        log_event("operation_started", stage=stage)

        def report(message):
            self.results.put(("progress", message, None))

        def worker():
            try:
                value = job(report) if cancellable else job()
                log_event("operation_completed", stage=stage, result="ok")
                self.results.put(("result", True, value))
            except (LiveError, ValueError) as exc:
                log_event("operation_failed", stage=stage, result="expected-error",
                          exception_type=type(exc).__name__)
                self.results.put(("result", False, str(exc) if isinstance(exc, LiveError) else
                                  "入力形式を確認してください。"))
            except Exception as exc:
                log_event("operation_failed", stage=stage, result="unexpected-error",
                          exception_type=type(exc).__name__)
                self.results.put(("result", False, "処理できませんでした。入力と CLI の版を確認してください。"))

        def poll():
            try:
                kind, success, value = self.results.get_nowait()
            except queue.Empty:
                if cancellable and not self.cancel_event.is_set():
                    elapsed = int(time.monotonic() - started)
                    if elapsed != last_elapsed[0]:
                        self.status.set(f"{last_message[0]}  ·  経過 {elapsed // 60}:{elapsed % 60:02d}")
                        last_elapsed[0] = elapsed
                self.root.after(75, poll)
                return
            if kind == "progress":
                last_message[0] = success
                last_elapsed[0] = -1
                self.status.set(success)
                self.root.after(75, poll)
                return
            self.busy = False
            was_cancelled = self.cancel_event.is_set()
            self.cancel_event = None
            self.cancellable = False
            self.active_cli = None
            if success:
                try:
                    finished(value)
                except Exception as exc:
                    log_event("ui_result_failed", stage=stage,
                              exception_type=type(exc).__name__)
                    self.status.set("読み込み後の画面表示でエラーが発生しました。診断ログを保存してください。")
                    messagebox.showerror("画面表示エラー",
                                         "読み込み結果を画面に表示できませんでした。診断ログを保存してください。",
                                         parent=self.root)
            else:
                if failed:
                    failed()
                if was_cancelled:
                    self.status.set("CLI の読み込みを中止しました。")
                else:
                    self.status.set(value)
                    messagebox.showerror("処理結果", value, parent=self.root)
            self.update_buttons()

        threading.Thread(target=worker, daemon=True).start()
        self.root.after(75, poll)

    def open_file(self):
        file = filedialog.askopenfilename(parent=self.root,
                                          filetypes=[("Proton Pass ファイル", "*.csv *.json *.zip")])
        if file:
            self.load_file(Path(file))

    def load_file(self, path):
        if self.pending_moves and not self.confirm_discard_pending_moves():
            return

        def job():
            items = read_export(path)
            groups = groups_for(items)
            return items, groups

        self.background("ローカルファイルを読み込んでいます…", job,
                        lambda result: self.install("offline", *result))

    def load_source(self, state):
        if self.pending_moves and not self.confirm_discard_pending_moves():
            return

        def job(report):
            cli = self.cli_factory()
            self.active_cli = cli
            cli.cancel_event = self.cancel_event
            cli.progress = report
            report("保管庫一覧を取得しています…")
            vaults = cli.vaults()
            report("ログイン項目を読み込んでいます…")
            items = cli.listing(vaults, state)
            report("利用できる操作を確認しています…")
            items = list(items.values())
            log_event("live_items_received", stage="live-load", item_count=len(items))
            report("重複候補を集計しています…")
            log_event("grouping_started", stage="domain-grouping", item_count=len(items))
            groups = groups_for(items) if state == "active" else {}
            log_event("grouping_completed", stage="live-load", item_count=len(items),
                      group_count=len(groups))
            return vaults, items, groups, cli.supports_writes(), cli.supports_move(), cli.supports_update()

        def finish(result):
            self.vaults, items, groups, self.can_write, self.can_move, self.can_update = result
            self.populate_destination_roots() if state == "active" else self.clear_destination_roots()
            self.install("live" if state == "active" else "trash", items, groups)

        self.background("公式 CLI からログイン項目を読み込んでいます…", job, finish,
                        cancellable=True, stage="live-load" if state == "active" else "trash-load")

    def load_live(self):
        self.load_source("active")

    def load_trash(self):
        self.load_source("trashed")

    def install(self, mode, items, prepared_groups=None, preserve=False, preferred_group=None):
        log_event("ui_render_started", stage=mode, item_count=len(items))
        started = time.monotonic()
        self.mode = mode
        if not preserve:
            self.choices = {}
            self.pending_moves.clear()
        self.all_items = list(items)
        self.groups = (prepared_groups if prepared_groups is not None else
                       groups_for(items) if mode in ("offline", "live") else {})
        self.trash = items if mode == "trash" else []
        if mode != "live":
            self.clear_destination_roots()
            if mode:
                hint = "CSV / JSON / ZIP の項目はライブ保管庫へ移動できません。" if mode == "offline" else "ゴミ箱から戻す操作は、復元後に行ってください。"
                self.destination_tree.insert("", "end", text=hint)
        if preserve:
            valid = {item.key for members in self.groups.values() for item in members}
            self.choices = {key: value for key, value in self.choices.items() if key in valid}
        self.group_keys = list(self.groups)
        self.render_generation += 1
        generation = self.render_generation
        self.group_list.delete(0, "end")
        self.table.delete(*self.table.get_children())
        self.caption.set("画面に一覧を反映しています…")
        if mode == "trash":
            state = "復元できます" if self.can_write else "CLI で復元を確認できません"
            self.status.set(f"ライブのゴミ箱  ·  ログイン {len(items)} 件  ·  {state}")
        elif mode:
            suffix = "  ·  CLI のゴミ箱操作は利用不可" if mode == "live" and not self.can_write else ""
            self.status.set(f"{'ライブ' if mode == 'live' else 'オフライン'}  ·  "
                            f"ログイン {len(items)} 件  ·  重複候補 {len(self.groups)} 組{suffix}")
        log_event("ui_render_state_ready", stage=mode, duration_ms=int((time.monotonic() - started) * 1000),
                  item_count=len(items), group_count=len(self.group_keys))
        self.busy = True
        self.update_buttons()
        self._insert_group_chunk(generation, 0, preferred_group)

    def clear_destination_roots(self):
        self.destination_tree.delete(*self.destination_tree.get_children())
        self.destination_targets.clear()
        self.destination_vault_iids.clear()

    def populate_destination_roots(self):
        self.clear_destination_roots()
        if not self.can_move:
            self.destination_tree.insert("", "end", text="CLIの移動機能は利用できません")
            return
        for index, (share, name) in enumerate(self.vaults.items()):
            iid = f"vault_{index}"
            self.destination_vault_iids[iid] = share
            self.destination_targets[iid] = {"share": share, "folder": "",
                                               "name": "保管庫の直下", "path": f"{name} / 保管庫の直下",
                                               "kind": "vault", "loaded": False}
            self.destination_tree.insert("", "end", iid=iid, text=name, open=False)
            self.destination_tree.insert(iid, "end", iid=f"{iid}_placeholder", text="フォルダ一覧を開く…")

    def destination_opened(self, _event=None):
        iid = self.destination_tree.focus()
        target = self.destination_targets.get(iid)
        if not target or target.get("kind") != "vault" or target.get("loaded") or self.busy:
            return
        target["loaded"] = True
        placeholder = f"{iid}_placeholder"
        if self.destination_tree.exists(placeholder):
            self.destination_tree.delete(placeholder)
        share = target["share"]

        def loaded(nodes):
            self.insert_destination_folders(iid, share, nodes)

        def failed():
            target["loaded"] = False
            if self.destination_tree.exists(iid):
                self.destination_tree.insert(iid, "end", iid=placeholder, text="再読込するには保管庫を閉じて開く")

        self.background("移動先のフォルダを読み込んでいます…",
                        lambda: self.cli_factory().folder_tree(share), loaded, failed)

    def insert_destination_folders(self, vault_iid, share, nodes):
        children = {}
        for folder_id, node in nodes.items():
            children.setdefault(node["parent"], []).append((folder_id, node))
        node_iids = {}
        pending = list(children.get("", []))
        inserted = set()
        while pending:
            next_pending = []
            progress = False
            for folder_id, node in pending:
                parent_id = node["parent"]
                if parent_id and parent_id not in node_iids:
                    next_pending.append((folder_id, node))
                    continue
                iid = f"{vault_iid}_folder_{len(node_iids)}"
                parent_iid = node_iids.get(parent_id, vault_iid)
                self.destination_targets[iid] = {
                    "share": share, "folder": folder_id, "name": node["path"],
                    "path": f"{self.vaults[share]} / {node['path']}", "kind": "folder",
                    "loaded": True,
                }
                node_iids[folder_id] = iid
                self.destination_tree.insert(parent_iid, "end", iid=iid, text=node["name"])
                inserted.add(folder_id)
                progress = True
                next_pending.extend(children.get(folder_id, []))
            if not progress:
                break
            pending = next_pending

    def table_drag_start(self, event):
        iid = self.table.identify_row(event.y)
        if not iid or self.mode != "live" or not self.can_move:
            self.drag_keys = []
            return
        if iid not in self.table.selection():
            self.table.selection_set(iid)
        self.drag_keys = [item.key for item in self.selected()]
        if self.drag_keys and any(self.choices.get(key) != "keep" for key in self.drag_keys):
            self.status.set("移動先へドラッグするには、選んだ全項目を先に「残す」にしてください。")

    def _tree_target_at_pointer(self, x_root, y_root):
        tree = self.destination_tree
        x, y = x_root - tree.winfo_rootx(), y_root - tree.winfo_rooty()
        if x < 0 or y < 0 or x >= tree.winfo_width() or y >= tree.winfo_height():
            return None
        iid = tree.identify_row(y)
        return (iid, self.destination_targets.get(iid)) if iid else None

    def table_drag_motion(self, event):
        if not getattr(self, "drag_keys", None):
            return
        found = self._tree_target_at_pointer(event.x_root, event.y_root)
        if found:
            iid, target = found
            self.destination_tree.selection_set(iid)
            if target:
                self.status.set(f"移動予定先: {target['path']}  ·  ドロップすると予定に追加します")

    def table_drag_release(self, event):
        keys = getattr(self, "drag_keys", [])
        self.drag_keys = []
        if not keys:
            return
        found = self._tree_target_at_pointer(event.x_root, event.y_root)
        if found and found[1]:
            self.drop_to_destination(keys, found[1])

    def destination_drag_over(self, event):
        iid = self.destination_tree.identify_row(event.y)
        if iid and iid in self.destination_targets:
            self.destination_tree.selection_set(iid)

    def global_drag_motion(self, event):
        if getattr(self, "drag_keys", None):
            self.table_drag_motion(event)

    def global_drag_release(self, event):
        if getattr(self, "drag_keys", None):
            self.table_drag_release(event)

    def destination_drop(self, event):
        # The initiating drag is tracked on the main table; releases are handled there.
        return None

    def drop_to_destination(self, keys, target):
        if self.mode != "live" or not self.can_move:
            self.status.set("ライブ読込後に移動できます。CSVでは保管庫を変更できません。")
            return False
        items = {item.key: item for item in self.all_items}
        selected = [items[key] for key in keys if key in items]
        if len(selected) != len(keys) or not selected:
            self.status.set("移動する項目を現在の一覧で確認できません。再読込してください。")
            return False
        if any(self.choices.get(item.key) != "keep" for item in selected):
            self.status.set("移動先へドラッグするには、選んだ全項目を先に「残す」にしてください。")
            return False
        share, folder, name = target["share"], target["folder"], target["name"]
        for item in selected:
            if item.key[0] == share and item.folder == folder:
                self.pending_moves.pop(item.key, None)
            else:
                self.pending_moves[item.key] = {"share": share, "folder": folder, "name": name,
                                                "path": target["path"]}
        self.status.set(f"移動予定 {len(self.pending_moves)} 件。保管庫はまだ変更されていません。最後に「移動を適用」を押してください。")
        self.update_buttons()
        self.render_items()
        return True

    def clear_pending_moves(self):
        self.pending_moves.clear()
        self.status.set("移動予定を取り消しました。保管庫は変更されていません。")
        self.update_buttons()
        self.render_items()

    def perform_pending_moves(self, cli, planned):
        results = []
        for item, target in planned:
            result = cli.move_kept(item, self.vaults, target["share"], target["folder"], target["name"])
            results.append((item.key, result))
        return results

    def apply_pending_moves(self):
        planned = []
        items = {item.key: item for item in self.all_items}
        for key, target in self.pending_moves.items():
            item = items.get(key)
            if item is None or self.choices.get(key) != "keep":
                messagebox.showwarning("移動予定を確認", "移動対象が一覧で「残す」になっていません。予定を解除して再設定してください。",
                                       parent=self.root)
                return
            planned.append((item, target.copy()))
        if not planned:
            return
        rows = [(item, f"移動先: {target['path']}") for item, target in planned]
        cross_vault = any(item.key[0] != target["share"] for item, target in planned)
        caution = ("\n別の保管庫へ移すと、アクセスできるメンバーが変わる場合があります。"
                   if cross_vault else "")
        self.review("移動の適用", rows, "移動を適用", lambda: self.execute_pending_moves(planned),
                    f"{len(planned)} 件を移動します。ここで適用するまでは、保管庫・フォルダは変更されません。{caution}")

    def execute_pending_moves(self, planned):
        preferred_group = self.current_group()

        def finished(results):
            by_key = dict(results)
            updated = []
            notices = []
            for item in self.all_items:
                result = by_key.get(item.key)
                if result is None:
                    updated.append(item)
                    continue
                if result.item is not None:
                    updated.append(result.item)
                    if result.item.key != item.key:
                        choice = self.choices.pop(item.key, None)
                        if choice:
                            self.choices[result.item.key] = choice
                else:
                    updated.append(item)
                notices.append((item.title, result))
            self.pending_moves.clear()
            verified = sum(1 for _, result in notices if result.verified)
            details = "\n".join(f"{title}: {result.message}" for title, result in notices)
            text = f"移動を確認できた項目 {verified} / {len(notices)} 件。\n{details}"
            self.refresh_after_action(updated, text, preferred_group)
            show = messagebox.showinfo if verified == len(notices) else messagebox.showwarning
            show("移動結果", text, parent=self.root)

        self.background("移動を適用して状態を確認しています…",
                        lambda: self.perform_pending_moves(self.cli_factory(), planned), finished,
                        lambda: self.status.set("移動に失敗しました。一覧はそのままです。移動先を再読込して確認してください。"))

    def _insert_group_chunk(self, generation, offset, preferred_group=None):
        if generation != self.render_generation:
            return
        stop = min(offset + 300, len(self.group_keys))
        for site, account in self.group_keys[offset:stop]:
            self.group_list.insert("end", f"{site}  ({len(self.groups[site, account])})  {account}")
        if stop < len(self.group_keys):
            self.status.set(f"重複候補を表示しています… {stop}/{len(self.group_keys)}")
            self.root.after(1, lambda: self._insert_group_chunk(generation, stop, preferred_group))
            return
        if self.group_keys:
            index = self.group_keys.index(preferred_group) if preferred_group in self.group_keys else 0
            self.group_list.selection_set(index)
        self.busy = False
        self.render_items()
        log_event("ui_render_completed", stage=self.mode, group_count=len(self.group_keys))
        self.update_buttons()

    def labels(self):
        return {"keep": "残す", "remove": "ゴミ箱候補" if self.mode == "live" else "除外候補"}

    def render_items(self):
        self.render_generation += 1
        generation = self.render_generation
        selected_group = self.group_list.curselection()
        group = self.group_keys[selected_group[0]] if selected_group else None
        self.visible = self.trash if self.mode == "trash" else self.groups.get(group, [])
        if group:
            self.caption.set(f"{group[0]}  /  {group[1]}  ·  Ctrl / Shift で複数選択")
        elif self.mode == "trash":
            self.caption.set("復元するログインを選択してください。")
        else:
            self.caption.set("登録可能ドメインとアカウントで比較")
        self.table.delete(*self.table.get_children())
        labels = self.labels()
        visible = self.visible
        def insert_chunk(offset=0):
            if generation != self.render_generation:
                return
            stop = min(offset + 200, len(visible))
            for index in range(offset, stop):
                item = visible[index]
                choice = self.choices.get(item.key, "")
                selection = labels.get(choice, "保留" if group else "ゴミ箱")
                tags = (choice,)
                if item.key in self.pending_moves:
                    selection = f"{selection}・移動予定"
                    tags = ("move-pending",)
                self.table.insert("", "end", iid=str(index), tags=tags,
                                  values=self.row(item, selection))
            if stop < len(visible):
                self.root.after(1, lambda: insert_chunk(stop))
            else:
                self.update_buttons()
        insert_chunk()
        self.update_buttons()

    @staticmethod
    def row(item, selection):
        return selection, item.title, item.origin, item.passkeys, item.email, item.username, ", ".join(item.hosts)

    def mark(self, value):
        ids = self.table.selection()
        for item in self.selected():
            if value:
                self.choices[item.key] = value
            else:
                self.choices.pop(item.key, None)
            if value != "keep":
                self.pending_moves.pop(item.key, None)
        self.render_items()
        self.table.selection_set(ids)
        self.update_buttons()

    def review(self, heading, rows, action, apply, note):
        dialog = tk.Toplevel(self.root)
        dialog.title(heading)
        dialog.geometry("1060x460")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=14)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=note, wraplength=970).pack(anchor="w", pady=(0, 8))
        table = self.make_table(panel, "none")
        for item, label in rows:
            table.insert("", "end", values=self.row(item, label))

        def confirm():
            if messagebox.askyesno(heading, f"「{action}」を実行しますか？", parent=dialog):
                dialog.destroy()
                apply()

        bar = ttk.Frame(panel)
        bar.pack(fill="x", pady=(8, 0))
        self.button(bar, "戻る", dialog.destroy)
        if apply:
            self.button(bar, action, confirm)
        dialog.grab_set()

    def preview_plan(self):
        try:
            targets, keepers = plan(self.groups, self.choices)
        except ValueError as exc:
            messagebox.showwarning("選択を確認", str(exc), parent=self.root)
            return
        labels = self.labels()
        if self.mode == "offline":
            offline_items = {item.key: item for members in self.groups.values() for item in members}
            rows = [(item, labels.get(self.choices.get(key), "保留"))
                    for key, item in offline_items.items()]
            self.review("オフラインの整理結果", rows, "照合結果 CSV を保存", self.save_report,
                        "選択を照合結果 CSV に保存します。元ファイルと保管庫は変更されません。")
            return
        rows = [(item, "ゴミ箱へ") for item in targets] + [(item, "残す") for item in keepers]
        extra = ("パスキーが「あり」または「不明」の項目を含みます。"
                 if any(item.passkeys != "なし" for item in targets) else "")
        action = (lambda: self.apply_change(targets, keepers)) if targets and self.can_write else None
        self.review("ライブ操作の確認", rows, "選んだ項目をゴミ箱へ", action,
                    f"移動 {len(targets)} 件 / 残す {len(keepers)} 件。{extra}")

    def save_report(self):
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")],
                                            initialfile="duplicates-review.csv",
                                            initialdir=str(Path.home()))
        if not path:
            return
        try:
            export_report(path, self.groups, self.choices)
        except FileExistsError:
            messagebox.showerror("保存先", "新しいファイル名を指定してください。", parent=self.root)
        except (OSError, ValueError):
            messagebox.showerror("保存先", "結果を保存できませんでした。", parent=self.root)
        else:
            self.status.set("照合結果 CSV を保存しました。")

    def preview_restore(self):
        targets = self.selected()
        self.review("復元の確認", [(item, "復元") for item in targets], "復元する",
                    lambda: self.apply_change(targets, [], restore=True),
                    f"{len(targets)} 件をゴミ箱から元の保管庫に戻します。")

    def current_group(self):
        selected = self.group_list.curselection()
        return self.group_keys[selected[0]] if selected else None

    def refresh_after_action(self, items, text, preferred_group=None):
        """Update the current screen without blanking the remaining candidates."""
        groups = groups_for(items) if self.mode in ("offline", "live") else {}
        self.install(self.mode, items, groups, preserve=True, preferred_group=preferred_group)
        self.status.set(text)

    def apply_change(self, targets, keepers, restore=False):
        vaults = self.vaults.copy()
        verb = "復元" if restore else "ゴミ箱への移動"
        preferred_group = self.current_group()

        def finish(result):
            verified, detail = result
            summary = f"{verb}を確認できた項目 {len(verified)} / {len(targets)} 件。"
            verified_keys = {item.key for item in verified}
            if self.mode == "live" and not restore:
                updated = [item for item in self.all_items if item.key not in verified_keys]
            elif self.mode == "trash" and restore:
                updated = [item for item in self.all_items if item.key not in verified_keys]
            else:
                updated = list(self.all_items)
            self.refresh_after_action(updated, summary + detail, preferred_group)
            show = messagebox.showwarning if detail else messagebox.showinfo
            show("操作結果", summary + "\n" + detail, parent=self.root)

        self.background(f"{verb}と状態の確認を行っています…",
                        lambda: self.cli_factory().change(targets, keepers, vaults, restore),
                        finish, lambda: self.status.set("処理に失敗しました。一覧はそのままです。ライブ状態を再読込して確認してください。"))

    def merge_dialog(self):
        selected = self.selected()
        group = self.current_group()
        if len(selected) != 1 or not group:
            return
        keeper = selected[0]
        members = self.groups.get(group, [])
        sources = [item for item in members if item.key != keeper.key]
        candidates = []
        for source in sources:
            for url in source.urls:
                if url not in keeper.urls and url not in [entry[0] for entry in candidates]:
                    candidates.append((url, source.title))
        if not candidates:
            messagebox.showinfo("URLを統合", "統合できる追加 URL がありません。", parent=self.root)
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("残す項目にURLを統合")
        dialog.geometry("900x490")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=16)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=f"残す項目: {keeper.title}  /  {keeper.origin}", wraplength=850).pack(anchor="w")
        ttk.Label(panel, text="追加する URL を選んでください。URL は保管庫に保存されるため、この画面内だけに表示します。",
                  wraplength=850).pack(anchor="w", pady=(6, 10))
        canvas = tk.Canvas(panel, highlightthickness=0)
        scroll = ttk.Scrollbar(panel, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda _: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        choices = []
        for url, source_title in candidates:
            chosen = tk.BooleanVar(value=True)
            ttk.Checkbutton(inner, text=f"{source_title}: {url}", variable=chosen).pack(anchor="w", fill="x", pady=2)
            choices.append((url, chosen))
        bar = ttk.Frame(panel)
        bar.pack(side="bottom", fill="x", pady=(10, 0))
        self.button(bar, "戻る", dialog.destroy)

        def apply_merge():
            chosen_urls = [url for url, flag in choices if flag.get()]
            if not chosen_urls:
                messagebox.showwarning("URLを選択", "追加する URL を少なくとも1つ選んでください。", parent=dialog)
                return
            if not messagebox.askyesno("URL統合の確認",
                                       f"選んだ {len(chosen_urls)} 件の URL を「{keeper.title}」へ追加します。\n\nCLI の仕様上、選んだ URL は更新中にこの PC 上の CLI プロセスへ引数として渡されます。URL のパスやクエリに一時トークンなどが含まれていないか確認してください。\n\n続行しますか？",
                                       parent=dialog):
                return
            dialog.destroy()
            preferred_group = group
            def finished(result):
                updated, detail = result
                if updated:
                    items = [updated if item.key == keeper.key else item for item in self.all_items]
                    self.refresh_after_action(items, f"URL統合: {detail}", preferred_group)
                else:
                    self.status.set(detail + " 一覧はそのままです。")
                show = messagebox.showinfo if updated and "エラー" not in detail else messagebox.showwarning
                show("URL統合", detail, parent=self.root)

            self.background("URLを統合して保存状態を確認しています…",
                            lambda: self.cli_factory().merge_urls(keeper, sources, self.vaults, chosen_urls),
                            finished,
                            lambda: self.status.set("URL統合に失敗しました。一覧はそのままです。再読込して確認してください。"))

        self.button(bar, "選んだURLを統合…", apply_merge)
        dialog.grab_set()

    def move_dialog(self):
        item = self.selected()[0]
        vaults = self.vaults.copy()
        dialog = tk.Toplevel(self.root)
        dialog.title("残す項目の移動先")
        dialog.geometry("590x280")
        dialog.transient(self.root)
        panel = ttk.Frame(dialog, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text=item.title, wraplength=530).pack(anchor="w")
        ttk.Label(panel, text=f"現在の保管庫  {item.origin}").pack(anchor="w", pady=(0, 8))
        ttk.Label(panel, text="移動先の保管庫").pack(anchor="w")
        vault = ttk.Combobox(panel, state="readonly",
                             values=[f"{name}  [{key[:12]}]" for key, name in vaults.items()])
        vault.pack(fill="x")
        vault.current(list(vaults).index(item.key[0]))
        ttk.Label(panel, text="移動先のフォルダ").pack(anchor="w", pady=(8, 0))
        folders = ttk.Combobox(panel, state="disabled")
        folders.pack(fill="x")
        note = ttk.Label(panel, text="")
        note.pack(anchor="w", pady=(4, 4))
        folder_ids = []
        folder_paths = {}

        def run_move():
            destination = list(vaults)[vault.current()]
            folder = folder_ids[folders.current()]
            name = folder_paths[folder]
            dialog.destroy()
            target = {"share": destination, "folder": folder, "name": name,
                      "path": f"{vaults[destination]} / {name}"}
            self.drop_to_destination([item.key], target)
            self.sidebar_tabs.select(self.destinations_tab)

        action = self.button(panel, "移動予定に追加", run_move)

        def refresh(_=None):
            share = list(vaults)[vault.current()]
            vault.configure(state="disabled")
            folders.configure(state="disabled")
            action.configure(state="disabled")
            note.configure(text="フォルダを読み込んでいます…")
            replies = queue.Queue()

            def lookup():
                try:
                    replies.put(self.cli_factory().folders(share))
                except Exception:
                    replies.put(None)

            def poll():
                if not dialog.winfo_exists():
                    return
                try:
                    found = replies.get_nowait()
                except queue.Empty:
                    dialog.after(75, poll)
                    return
                vault.configure(state="readonly")
                if found is None:
                    note.configure(text="フォルダを取得できません。CLI の版と権限を確認してください。")
                    return
                folder_ids[:] = list(found)
                folder_paths.clear()
                folder_paths.update(found)
                folders.configure(state="readonly",
                                  values=[value if not key else f"{value}  [{key[:12]}]"
                                          for key, value in found.items()])
                preferred = item.folder if share == item.key[0] else ""
                folders.current(folder_ids.index(preferred) if preferred in folder_ids else 0)
                action.configure(state="normal")
                note.configure(text="")

            threading.Thread(target=lookup, daemon=True).start()
            dialog.after(75, poll)

        vault.bind("<<ComboboxSelected>>", refresh)
        dialog.grab_set()
        refresh()


if __name__ == "__main__":
    root = tk.Tk()
    App(root)
    root.mainloop()


