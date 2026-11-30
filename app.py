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
APP_VERSION = "1.0.9"
COLUMNS = ("selection", "title", "vault", "passkey", "email", "user", "hosts")
LABELS = ("選択", "ログイン項目", "保管庫 / 参照元", "パスキー", "メール", "ユーザー名", "ホスト")
WIDTHS = (105, 145, 140, 65, 160, 100, 230)


class App:
    def __init__(self, root, cli_factory=PassCLI):
        self.root = root
        self.cli_factory = cli_factory
        self.mode = ""
        self.groups = {}
        self.choices = {}
        self.visible = []
        self.trash = []
        self.group_keys = []
        self.vaults = {}
        self.can_write = False
        self.can_move = False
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
        ttk.Label(group_panel, text="重複候補").pack(anchor="w", pady=(0, 5))
        sidebar = ttk.Frame(group_panel)
        sidebar.pack(fill="both", expand=True)
        self.group_list = tk.Listbox(sidebar, width=28, exportselection=False,
                                     font=("Yu Gothic UI", 10), borderwidth=1)
        scrollbar = ttk.Scrollbar(sidebar, command=self.group_list.yview)
        self.group_list.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        self.group_list.pack(side="left", fill="both", expand=True)
        self.group_list.bind("<<ListboxSelect>>", lambda _: self.render_items())

        self.caption = tk.StringVar(value="登録可能ドメインとアカウントで比較")
        ttk.Label(detail, textvariable=self.caption, wraplength=760).pack(anchor="w", pady=(0, 5))
        self.table = self.make_table(detail, selectmode="extended")
        self.table.tag_configure("keep", background="#e4f5ee")
        self.table.tag_configure("remove", background="#fde9e5")
        self.table.bind("<<TreeviewSelect>>", lambda _: self.update_buttons())
        row = ttk.Frame(detail)
        row.pack(fill="x", pady=(8, 0))
        self.keep = self.button(row, "残す", lambda: self.mark("keep"))
        self.remove = self.button(row, "除外候補", lambda: self.mark("remove"))
        self.clear = self.button(row, "保留", lambda: self.mark(""))
        self.move = self.button(row, "残す項目の移動先…", self.move_dialog)
        self.preview = self.button(row, "プレビュー…", self.preview_plan)
        self.restore = self.button(row, "選んだ項目を復元…", self.preview_restore)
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
        self.remove.configure(text="ゴミ箱候補" if self.mode == "live" else "除外候補")
        for button, enabled in (
            (self.open_button, True), (self.sample_button, True), (self.live_button, True),
            (self.trash_button, True), (self.keep, can_mark), (self.remove, can_mark),
            (self.clear, can_mark), (self.preview, active_view and bool(self.groups)),
            (self.move, self.mode == "live" and self.can_move and len(selected) == 1
             and self.choices.get(selected[0].key) == "keep"),
            (self.restore, self.mode == "trash" and self.can_write and bool(selected)),
        ):
            button.configure(state="normal" if enabled and not self.busy else "disabled")
        self.cancel_button.configure(
            state="normal" if self.busy and self.cancellable and
            self.cancel_event and not self.cancel_event.is_set() else "disabled")

    def close(self):
        if self.busy:
            note = "「読込を中止」を押してから閉じてください。" if self.cancellable else "結果が表示されるまでお待ちください。"
            messagebox.showinfo("処理中", note, parent=self.root)
        else:
            self.root.destroy()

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
        def job():
            items = read_export(path)
            groups = groups_for(items)
            return items, groups

        self.background("ローカルファイルを読み込んでいます…", job,
                        lambda result: self.install("offline", *result))

    def load_source(self, state):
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
            return vaults, items, groups, cli.supports_writes(), cli.supports_move()

        def finish(result):
            self.vaults, items, groups, self.can_write, self.can_move = result
            self.install("live" if state == "active" else "trash", items, groups)

        self.background("公式 CLI からログイン項目を読み込んでいます…", job, finish,
                        cancellable=True, stage="live-load" if state == "active" else "trash-load")

    def load_live(self):
        self.load_source("active")

    def load_trash(self):
        self.load_source("trashed")

    def install(self, mode, items, prepared_groups=None):
        log_event("ui_render_started", stage=mode, item_count=len(items))
        started = time.monotonic()
        self.mode = mode
        self.choices = {}
        self.groups = (prepared_groups if prepared_groups is not None else
                       groups_for(items) if mode in ("offline", "live") else {})
        self.trash = items if mode == "trash" else []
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
        self._insert_group_chunk(generation, 0)

    def _insert_group_chunk(self, generation, offset):
        if generation != self.render_generation:
            return
        stop = min(offset + 300, len(self.group_keys))
        for site, account in self.group_keys[offset:stop]:
            self.group_list.insert("end", f"{site}  ({len(self.groups[site, account])})  {account}")
        if stop < len(self.group_keys):
            self.status.set(f"重複候補を表示しています… {stop}/{len(self.group_keys)}")
            self.root.after(1, lambda: self._insert_group_chunk(generation, stop))
            return
        if self.group_keys:
            self.group_list.selection_set(0)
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
                self.table.insert("", "end", iid=str(index), tags=(choice,),
                                  values=self.row(item, labels.get(choice, "保留" if group else "ゴミ箱")))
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

    def invalidate(self, text):
        self.install("", [])
        self.status.set(text)

    def apply_change(self, targets, keepers, restore=False):
        vaults = self.vaults.copy()
        verb = "復元" if restore else "ゴミ箱への移動"

        def finish(result):
            verified, detail = result
            summary = f"{verb}を確認できた項目 {len(verified)} / {len(targets)} 件。"
            self.invalidate(summary + detail + " ライブ読込またはゴミ箱を開いて確認できます。")
            show = messagebox.showwarning if detail else messagebox.showinfo
            show("操作結果", summary + "\n" + detail, parent=self.root)

        self.background(f"{verb}と状態の確認を行っています…",
                        lambda: self.cli_factory().change(targets, keepers, vaults, restore),
                        finish, lambda: self.invalidate("ライブの状態を再読込してください。"))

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
            warning = "\n別の保管庫に移すとアクセスできるメンバーが変わることがあります。" if destination != item.key[0] else ""
            if not messagebox.askyesno("移動を確認",
                                       f"{item.title}\n{vaults[destination]} / {name} に移動します。{warning}",
                                       parent=dialog):
                return
            dialog.destroy()

            def finished(result):
                self.invalidate(result + " ライブ読込で整理を続けられます。")
                messagebox.showinfo("操作結果", result, parent=self.root)

            self.background("残す項目を移動して状態を確認しています…",
                            lambda: self.cli_factory().move_kept(item, vaults, destination, folder, name),
                            finished, lambda: self.invalidate("ライブの状態を再読込してください。"))

        action = self.button(panel, "移動を確認…", run_move)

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


