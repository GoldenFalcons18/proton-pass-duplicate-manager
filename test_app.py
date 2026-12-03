import json
import tempfile
import tkinter as tk
import time
import unittest
import zipfile
from pathlib import Path
from tkinter import ttk
from unittest.mock import patch

from app import App
from app_resources import resource_dir
from duplicates import domain, export_report, groups_for, hosts_from, plan, read_export, suffix_rules
from pass_live import LiveError, PassCLI, locate_pass_cli


def item(item_id, share="vault-1", folder=None, passkeys=None):
    url = "https://mail.google.com/login" if item_id == "keep" else "https://accounts.google.com/signin"
    return {
        "id": item_id, "share_id": share, "folder_id": folder, "modify_time": "2026-01-01",
        "content": {"title": item_id, "content": {"Login": {
            "email": "crew@example.invalid", "urls": [url],
            "username": item_id, "password": "synthetic-only", "passkeys": passkeys,
        }}},
    }


class FakeCLI(PassCLI):
    def __init__(self):
        super().__init__("mock")
        self.active = {"vault-1": {"keep": item("keep", passkeys=[{"private": "synthetic"}]),
                                   "remove": item("remove", passkeys=[])}, "vault-2": {}}
        self.trash = {"vault-1": {}, "vault-2": {}}
        self.commands = []
        self.fail_after_trash = False
        self.fail_folder_move = False

    def run(self, *args, reason=""):
        self.commands.append(args)
        if "--help" in args:
            return b"--share-id --item-id --show-secrets --from-share-id --to-share-id --to-folder-id --to-share-root --field"
        if args[:2] == ("vault", "list"):
            result = {"vaults": [{"share_id": "vault-1", "name": "Personal"},
                                 {"share_id": "vault-2", "name": "Team"}]}
        elif args[:2] == ("folder", "list"):
            result = [{"id": "folder", "content": {"name": "Logins"}, "parent_folder_id": None}]
        elif args[:2] == ("item", "list"):
            if "--show-secrets" not in args:
                raise AssertionError("Current CLI needs explicit full JSON")
            share = self.option(args, "--share-id")
            data = self.trash if "trashed" in args else self.active
            result = {"items": list(data[share].values())}
        elif args[:2] in (("item", "trash"), ("item", "untrash")):
            share = self.option(args, "--share-id")
            source, dest = (self.active, self.trash) if args[1] == "trash" else (self.trash, self.active)
            item_id = self.option(args, "--item-id")
            dest[share][item_id] = source[share].pop(item_id)
            if self.fail_after_trash:
                raise LiveError("synthetic failure after commit")
            return b"ok"
        elif args[:2] == ("item", "move"):
            source, key = self.option(args, "--from-share-id"), self.option(args, "--item-id")
            record = self.active[source][key]
            target = self.option(args, "--to-share-id")
            folder = self.option(args, "--to-folder-id")
            if target:
                del self.active[source][key]
                key = "new-id"
                record.update(id=key, share_id=target, folder_id=None)
                self.active[target][key] = record
            else:
                if self.fail_folder_move:
                    raise LiveError("synthetic folder failure")
                record["folder_id"] = folder
            return key.encode()
        elif args[:2] == ("item", "update"):
            share = self.option(args, "--share-id")
            key = self.option(args, "--item-id")
            field_index = args.index("--field")
            urls = args[field_index + 1].split("=", 1)[1].split(", ")
            record = self.active[share][key]
            record["content"]["content"]["Login"]["urls"] = urls
            return b"Item updated successfully"
        else:
            raise AssertionError(args)
        return json.dumps(result).encode()

    @staticmethod
    def option(args, name):
        for index, arg in enumerate(args):
            if arg == name and index + 1 < len(args):
                return args[index + 1]
            if arg.startswith(name + "="):
                return arg.split("=", 1)[1]
        return None


class OfflineTests(unittest.TestCase):
    def test_resources_use_pyinstaller_bundle_directory(self):
        import sys
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(sys, "_MEIPASS", temp, create=True):
                self.assertEqual(resource_dir(__file__), Path(temp))

    def test_csv_grouping_and_report(self):
        sample = Path(__file__).with_name("sample.csv")
        original = sample.read_bytes()
        self.assertGreater(len(suffix_rules()), 9000)
        groups = groups_for(read_export(sample))
        self.assertIn(("google.com", "crew@example.invalid"), groups)
        self.assertIn(("amazon.co.jp", "wallet@example.invalid"), groups)
        self.assertEqual(len(groups), 2)
        google = groups["google.com", "crew@example.invalid"]
        self.assertEqual([i.passkeys for i in google], ["あり", "なし"])
        self.assertEqual(len(google), 2)
        self.assertEqual(domain("a.service.com.au"), "service.com.au")
        self.assertEqual(domain("a.service.co.uk"), "service.co.uk")
        self.assertEqual(domain("a.one.github.io"), "one.github.io")
        self.assertEqual(domain("x.y.ck"), "x.y.ck")
        self.assertEqual(domain("x.www.ck"), "www.ck")
        self.assertEqual(hosts_from("https://abc.google.com/path?q=synthetic-secret"),
                         ("abc.google.com",))
        with self.assertRaises(ValueError):
            plan(groups, {google[1].key: "remove"})
        choices = {google[0].key: "keep", google[1].key: "remove"}
        self.assertEqual(plan(groups, choices), ([google[1]], [google[0]]))
        with tempfile.TemporaryDirectory() as temp:
            report = Path(temp) / "report.csv"
            export_report(report, groups, choices)
            saved = report.read_text(encoding="utf-8-sig")
            self.assertIn("除外候補", saved)
            self.assertNotIn("synthetic-1", saved)
            with self.assertRaises(FileExistsError):
                export_report(report, groups, choices)
        self.assertEqual(sample.read_bytes(), original)

    def test_export_zip_passkey_status(self):
        def record(ordinal, passkeys, state=1):
            login = {"itemEmail": "crew@example.invalid", "urls": ["https://google.com"],
                     "password": "must-not-be-retained"}
            if passkeys is not None:
                login["passkeys"] = passkeys
            return {"state": state, "data": {"type": "login", "metadata": {"name": str(ordinal)},
                                            "content": login}}
        rows = [record(1, [{"key": "private"}]), record(2, []), record(3, None), record(4, [], 2)]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("Proton Pass/data.json",
                                 json.dumps({"vaults": {"v": {"name": "Test", "items": rows}}}))
            items = read_export(path)
        self.assertEqual([i.passkeys for i in items], ["あり", "なし", "不明"])
        self.assertNotIn("must-not-be-retained", repr(items))


class LiveTests(unittest.TestCase):
    def test_invalid_id_error_identifies_field_without_echoing_value(self):
        from pass_live import checked_id
        self.assertEqual(checked_id("-synthetic-id", "ログイン項目 ID"), "-synthetic-id")
        with self.assertRaisesRegex(LiveError, "保管庫 ID") as raised:
            checked_id("", "保管庫 ID")
        self.assertNotIn("secret", str(raised.exception))

    def test_cli_read_can_be_cancelled_while_waiting(self):
        from threading import Event
        import subprocess

        cancel = Event()

        class WaitingProcess:
            returncode = -15

            def __init__(self):
                self.terminated = False
                self.communicate_calls = 0

            def communicate(self, timeout=None):
                self.communicate_calls += 1
                if self.communicate_calls == 1:
                    cancel.set()
                    raise subprocess.TimeoutExpired("mock", timeout)
                return b"", None

            def terminate(self):
                self.terminated = True

            def poll(self):
                return -9 if self.terminated else None

            def kill(self):
                self.terminated = True

        process = WaitingProcess()
        cli = PassCLI("mock")
        cli.cancel_event = cancel
        with patch("pass_live.subprocess.Popen", return_value=process):
            with self.assertRaisesRegex(LiveError, "中止"):
                cli.run("item", "list")
        self.assertTrue(process.terminated)

    def test_diagnostic_logger_accepts_only_privacy_limited_fields(self):
        from diagnostic_log import event
        event("synthetic_event", stage="live-load", duration_ms=12, result="ok")
        with self.assertRaises(TypeError):
            event("synthetic_event", token="synthetic-secret")

    def setUp(self):
        self.cli = FakeCLI()
        self.vaults = self.cli.vaults()
        items = self.cli.listing(self.vaults, "active")
        self.keep = items["vault-1", "keep"]
        self.remove = items["vault-1", "remove"]

    def test_explicit_trash_and_recovery(self):
        self.assertEqual(self.keep.passkeys, "あり")
        self.assertEqual(self.remove.passkeys, "なし")
        verified, detail = self.cli.change([self.remove], [self.keep], self.vaults)
        self.assertEqual((verified, detail), ([self.remove], ""))
        self.assertIn("keep", self.cli.active["vault-1"])
        listed = self.cli.listing(self.vaults, "trashed")
        verified, detail = self.cli.change(list(listed.values()), [], self.vaults, restore=True)
        self.assertEqual(len(verified), 1)
        self.assertEqual(detail, "")
        self.assertFalse(self.cli.trash["vault-1"])
        self.assertFalse(any("delete" in command for command in self.cli.commands))

    def test_stale_item_and_failed_return_after_commit(self):
        record = self.cli.active["vault-1"]["keep"]
        record["modify_time"] = "new revision"
        verified, message = self.cli.change([self.remove], [self.keep], self.vaults)
        self.assertFalse(verified)
        self.assertIn("変更", message)
        self.assertFalse(self.cli.trash["vault-1"])
        self.cli.fail_after_trash = True
        fresh = self.cli.listing(self.vaults, "active")["vault-1", "keep"]
        verified, message = self.cli.change([self.remove], [fresh], self.vaults)
        self.assertEqual(verified, [self.remove])
        self.assertIn("エラー", message)

    def test_cross_vault_folder_and_partial_failure(self):
        self.cli.fail_folder_move = True
        result = self.cli.move_kept(self.keep, self.vaults, "vault-2", "folder", "Logins")
        self.assertFalse(result.verified)
        self.assertIn("保管庫「Team」への移動は確認済み", result.message)
        self.assertNotIn("keep", self.cli.active["vault-1"])
        self.cli.fail_folder_move = False
        current = self.cli.listing(self.vaults, "active")["vault-2", "new-id"]
        result = self.cli.move_kept(current, self.vaults, "vault-2", "folder", "Logins")
        self.assertTrue(result.verified)
        self.assertIn("移動を確認", result.message)
        self.assertEqual(self.cli.active["vault-2"]["new-id"]["folder_id"], "folder")

    def test_merge_urls_is_verified_and_keeps_password_data_local(self):
        merged, message = self.cli.merge_urls(self.keep, [self.remove], self.vaults)
        self.assertEqual(merged.urls, ("https://mail.google.com/login", "https://accounts.google.com/signin"))
        self.assertIn("確認", message)
        self.assertNotIn("synthetic-only", repr(merged))
        command = next(command for command in self.cli.commands
                       if command[:2] == ("item", "update") and "--help" not in command)
        self.assertIn("urls=https://mail.google.com/login, https://accounts.google.com/signin", command)

    def test_cli_discovery_in_standard_windows_install_folder(self):
        for folder in ("ProtonPass", "Proton Pass CLI"):
            with self.subTest(folder=folder):
                with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as temp:
                    executable = Path(temp) / "Programs" / folder / "pass-cli.exe"
                    executable.parent.mkdir(parents=True)
                    executable.touch()
                    with patch.dict("os.environ", {"LOCALAPPDATA": temp}), patch("pass_live.shutil.which", return_value=None):
                        self.assertEqual(locate_pass_cli(), str(executable))


class GuiTests(unittest.TestCase):
    def test_folder_tree_filters_duplicate_item_list(self):
        root = tk.Tk()
        root.withdraw()
        cli = FakeCLI()
        try:
            for raw in cli.active["vault-1"].values():
                raw["folder_id"] = "folder"
            app = App(root, cli_factory=lambda: cli)
            app.vaults = cli.vaults()
            items = list(cli.listing(app.vaults, "active").values())
            app.install("live", items)
            while app.busy:
                root.update()
            vault_iid = app.browse_tree.get_children("")[0]
            app.browse_tree.focus(vault_iid)
            app.browse_opened()
            while app.busy:
                root.update()
            folder_iid = next(iid for iid, target in app.browse_targets.items()
                              if target.get("folder") == "folder")
            app.browse_tree.selection_set(folder_iid)
            root.update()
            self.assertEqual(len(app.duplicate_rows), 2)
            self.assertTrue(all(item.folder == "folder" for _, item in app.duplicate_rows))
            self.assertEqual(app.current_group(), ("google.com", "crew@example.invalid"))
        finally:
            root.destroy()

    def test_single_apply_confirms_trash_and_folder_move_together(self):
        root = tk.Tk()
        root.withdraw()
        cli = FakeCLI()
        try:
            app = App(root, cli_factory=lambda: cli)
            app.vaults = cli.vaults()
            app.can_move = True
            app.can_write = True
            items = list(cli.listing(app.vaults, "active").values())
            app.install("live", items)
            while app.busy:
                root.update()
            keeper = next(value for value in items if value.key[1] == "keep")
            discarded = next(value for value in items if value.key[1] == "remove")
            app.choices[discarded.key] = "remove"
            app.drop_to_destination([keeper.key], {"share": "vault-1", "folder": "folder",
                                                   "name": "Logins", "path": "Personal / Logins"})
            app.update_buttons()
            self.assertEqual(app.choices[keeper.key], "keep")
            self.assertEqual(app.row(keeper, "残す")[3], "Personal / Logins")
            self.assertIn("ゴミ箱 1 / 移動 1", app.apply_moves_button.cget("text"))
            app.apply_moves_button.invoke()
            dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))

            def descendants(widget):
                yield widget
                for child in widget.winfo_children():
                    yield from descendants(child)

            buttons = [widget for widget in descendants(dialog) if isinstance(widget, ttk.Button)]
            self.assertTrue(any(button.cget("text") == "適用" for button in buttons))
            self.assertIn("remove", cli.active["vault-1"])
            self.assertIsNone(cli.active["vault-1"]["keep"]["folder_id"])
            with patch("app.messagebox.askyesno", return_value=True), \
                    patch("app.messagebox.showinfo"), patch("app.messagebox.showwarning"):
                next(button for button in buttons if button.cget("text") == "適用").invoke()
                deadline = time.monotonic() + 10
                while app.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                while app.busy:
                    root.update()
            self.assertNotIn("remove", cli.active["vault-1"])
            self.assertEqual(cli.active["vault-1"]["keep"]["folder_id"], "folder")
            self.assertFalse(app.pending_moves)
        finally:
            root.destroy()

    def test_drag_move_is_queued_until_apply(self):
        root = tk.Tk()
        root.deiconify()
        cli = FakeCLI()
        try:
            app = App(root, cli_factory=lambda: cli)
            app.vaults = cli.vaults()
            app.can_move = True
            items = list(cli.listing(app.vaults, "active").values())
            app.install("live", items)
            while app.busy:
                root.update()
            app.populate_destination_roots()
            vault_iid = app.destination_tree.get_children("")[0]
            app.destination_tree.focus(vault_iid)
            app.destination_opened()
            while app.busy:
                root.update()
            folder_target = next(target for target in app.destination_targets.values()
                                 if target["folder"] == "folder")
            folder_iid = next(iid for iid, target in app.destination_targets.items()
                              if target["folder"] == "folder")
            app.destination_tree.item(vault_iid, open=True)
            app.sidebar_tabs.select(app.destinations_tab)
            root.update_idletasks()
            keeper = next(value for value in items if value.key[1] == "keep")
            source_box = app.table.bbox("0")
            target_box = app.destination_tree.bbox(folder_iid)
            self.assertTrue(source_box and target_box)
            sx, sy = source_box[0] + 12, source_box[1] + source_box[3] // 2
            dx = app.destination_tree.winfo_rootx() + target_box[0] + 12
            dy = app.destination_tree.winfo_rooty() + target_box[1] + target_box[3] // 2
            app.table.event_generate("<ButtonPress-1>", x=sx, y=sy)
            root.update()
            app.table.event_generate("<B1-Motion>", x=dx - app.table.winfo_rootx(),
                                     y=dy - app.table.winfo_rooty(), rootx=dx, rooty=dy, state=256)
            root.update()
            app.table.event_generate("<ButtonRelease-1>", x=dx - app.table.winfo_rootx(),
                                     y=dy - app.table.winfo_rooty(), rootx=dx, rooty=dy)
            root.update()
            self.assertEqual(app.pending_moves[keeper.key]["folder"], folder_target["folder"])
            self.assertIsNone(cli.active["vault-1"]["keep"]["folder_id"])
            self.assertFalse(any(command[:2] == ("item", "move") for command in cli.commands))
            app.apply_pending_moves()
            dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))

            def descendants(widget):
                yield widget
                for child in widget.winfo_children():
                    yield from descendants(child)

            apply_button = next(widget for widget in descendants(dialog)
                                if isinstance(widget, ttk.Button) and widget.cget("text") == "適用")
            with patch("app.messagebox.askyesno", return_value=True), \
                    patch("app.messagebox.showinfo"), patch("app.messagebox.showwarning"):
                apply_button.invoke()
                deadline = time.monotonic() + 10
                while app.busy and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                while app.busy:
                    root.update()
                self.assertEqual(cli.active["vault-1"]["keep"]["folder_id"], "folder")
                self.assertFalse(app.pending_moves)
                self.assertTrue(any(command[:2] == ("item", "move") for command in cli.commands))
        finally:
            root.destroy()

    def test_live_refresh_keeps_remaining_duplicate_group_visible(self):
        root = tk.Tk()
        try:
            root.withdraw()
            app = App(root)
            items = read_export(Path(__file__).with_name("sample.csv"))
            app.install("live", items)
            while app.busy:
                root.update()
            app.choices[items[0].key] = "keep"
            google = ("google.com", "crew@example.invalid")
            updated = [entry for entry in items if entry not in app.groups[google]] + [
                app.groups[google][0]]
            app.refresh_after_action(updated, "合成テスト", ("amazon.co.jp", "wallet@example.invalid"))
            while app.busy:
                root.update()
            self.assertEqual(app.mode, "live")
            self.assertEqual(len(app.groups), 1)
            self.assertEqual(app.current_group(), ("amazon.co.jp", "wallet@example.invalid"))
            self.assertEqual(len(app.all_items), len(updated))
        finally:
            root.destroy()

    def test_select_keep_remove_passkeys_and_confirm_preview(self):
        root = tk.Tk()
        try:
            root.withdraw()
            app = App(root)
            self.assertIn("v1.3.0", root.title())
            app.install("offline", read_export(Path(__file__).with_name("sample.csv")))
            index = next(i for i, (group, _) in enumerate(app.duplicate_rows)
                         if group == ("google.com", "crew@example.invalid"))
            app.duplicate_list.selection_clear(0, "end")
            app.duplicate_list.selection_set(index)
            app.render_items()
            self.assertEqual(app.table.set("0", "passkey"), "あり")
            app.table.selection_set("0")
            app.update_buttons()
            app.keep.invoke()
            app.table.selection_set("1")
            app.update_buttons()
            app.remove.invoke()
            self.assertEqual(app.table.set("1", "selection"), "除外候補")
            with patch.object(app, "save_report") as saved, patch("app.messagebox.askyesno", return_value=False):
                app.preview.invoke()
                dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))
                children = dialog.winfo_children()[0].winfo_children()[-1].winfo_children()
                children[-1].invoke()
                saved.assert_not_called()
            dialog.destroy()
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()


