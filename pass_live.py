"""Local adapter for Proton's official pass-cli executable."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from duplicates import Item, hosts_from, passkey_status, urls_from
from diagnostic_log import event as log_event


class LiveError(Exception):
    pass


@dataclass(frozen=True)
class MoveResult:
    item: Item | None
    verified: bool
    message: str


def records(payload, field):
    result = payload.get(field) if isinstance(payload, dict) else payload
    if not isinstance(result, list) or not all(isinstance(row, dict) for row in result):
        raise LiveError("CLI の JSON 形式に対応していません。CLI を更新してください。")
    return result


def first_text(data, *keys):
    return next((data[key] for key in keys if isinstance(data.get(key), str)), "")


def checked_id(value, label="ID"):
    if (not isinstance(value, str) or not value or
            any(c.isspace() or ord(c) < 32 for c in value)):
        raise LiveError(f"CLI の{label}が空か、空白を含むため確認できません。ID の値や保管庫データは送らず、この表示をサポートに伝えてください。")
    return value


def login_item(raw, share, name):
    item_id = checked_id(first_text(raw, "id", "item_id"), "ログイン項目 ID")
    if raw.get("share_id", share) != share:
        raise LiveError("CLI の保管庫 ID が一致しません。")
    meta = raw.get("content")
    meta = meta if isinstance(meta, dict) else {}
    inner = meta.get("content", meta)
    inner = inner if isinstance(inner, dict) else {}
    login = inner.get("Login", inner.get("login"))
    if not isinstance(login, dict):
        login = next((candidate for candidate in (inner, raw)
                      if "urls" in candidate or "url" in candidate), None)
    if login is None:
        raise LiveError("CLI のログイン項目形式に対応していません。")
    if first_text(raw, "item_type", "type").lower() not in ("", "login"):
        raise LiveError("CLI がログイン以外の項目を返しました。")
    version_data = [meta, login, raw.get("revision"), raw.get("modify_time")]
    version = hashlib.sha256(json.dumps(version_data, sort_keys=True).encode()).hexdigest()
    return Item((share, item_id), first_text(meta, "title", "name") or first_text(raw, "title", "name"),
                first_text(login, "email", "item_email", "itemEmail").strip(),
                first_text(login, "username", "item_username", "itemUsername").strip(),
                hosts_from(login.get("urls", login.get("url")) or []), name, version,
                passkey_status(login.get("passkeys", login.get("pass_keys"))),
                first_text(raw, "folder_id"),
                urls=urls_from(login.get("urls", login.get("url")) or []))


class PassCLI:
    def __init__(self, exe=None):
        self.exe = exe or locate_pass_cli()
        if not self.exe:
            raise LiveError("ライブ接続には、Proton Pass の公式補助プログラム（Proton Pass CLI）が別途必要です。まだ入れていない場合は、次の公式ページからインストールしてください。\nhttps://protonpass.github.io/pass-cli/get-started/installation/\n\nCSV の読込・重複確認・整理結果の保存は、これを入れなくても使えます。")
        self.full_list_flag = None
        self.progress = lambda message: None
        self.cancel_event = None
        self.current_process = None
        self.process_lock = threading.Lock()

    def cancel(self):
        if self.cancel_event:
            self.cancel_event.set()
        with self.process_lock:
            process = self.current_process
            if process and process.poll() is None:
                try:
                    if os.name == "nt":
                        subprocess.Popen(
                            ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    process.kill()
                    log_event("cli_process_killed", stage="live-load")
                except OSError as exc:
                    log_event("cli_kill_failed", stage="live-load",
                              exception_type=type(exc).__name__)

    def run(self, *args, reason="Review duplicate login metadata"):
        command = (" ".join(args[:2]) if len(args) >= 2 and
                   (args[0], args[1]) in {
                       ("vault", "list"), ("folder", "list"), ("item", "list"),
                       ("item", "trash"), ("item", "untrash"), ("item", "move"),
                       ("item", "update")
                   } else "other")
        stage = f"capability:{command}" if len(args) > 2 and args[2] == "--help" else command
        started = time.monotonic()
        log_event("cli_start", stage=stage)
        env = dict(os.environ)
        env.pop("PROTON_PASS_PERSONAL_ACCESS_TOKEN", None)
        env.update(PASS_LOG_LEVEL="off", PROTON_PASS_DISABLE_TELEMETRY="1",
                   PROTON_PASS_AGENT_REASON=reason)
        try:
            if self.cancel_event and self.cancel_event.is_set():
                raise LiveError("読み込みを中止しました。")
            process = subprocess.Popen(
                [self.exe, *args], env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with self.process_lock:
                self.current_process = process
            started = time.monotonic()
            while True:
                if self.cancel_event and self.cancel_event.is_set():
                    if process.poll() is None:
                        process.kill()
                    try:
                        process.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()
                    log_event("cli_cancelled", stage=stage,
                              duration_ms=int((time.monotonic() - started) * 1000))
                    raise LiveError("読み込みを中止しました。")
                try:
                    stdout, _ = process.communicate(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() - started >= 45:
                        if process.poll() is None:
                            process.kill()
                        try:
                            process.communicate(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.communicate()
                        log_event("cli_timeout", stage=stage,
                                  duration_ms=int((time.monotonic() - started) * 1000))
                        raise LiveError("CLI が45秒以内に応答しませんでした。診断ログを保存してください。")
        except (OSError, subprocess.SubprocessError):
            log_event("cli_start_failed", stage=stage,
                      duration_ms=int((time.monotonic() - started) * 1000),
                      exception_type="process-error")
            raise LiveError("CLI を起動できません。ローカルの CLI と接続を確認してください。") from None
        finally:
            with self.process_lock:
                self.current_process = None
        class Result:
            pass
        result = Result()
        result.returncode = process.returncode
        result.stdout = stdout
        if result.returncode:
            log_event("cli_failed", stage=stage, duration_ms=int((time.monotonic() - started) * 1000),
                      return_code=result.returncode)
            raise LiveError("CLI が処理を拒否しました。ログイン状態・権限・CLI の版を確認してください。")
        log_event("cli_completed", stage=stage,
                  duration_ms=int((time.monotonic() - started) * 1000), return_code=0)
        return result.stdout

    def json(self, *args):
        try:
            return json.loads(self.run(*args, "--output", "json"))
        except (ValueError, UnicodeError):
            raise LiveError("CLI から JSON を読み取れません。") from None

    def vaults(self):
        vaults = {}
        for row in records(self.json("vault", "list"), "vaults"):
            share = checked_id(first_text(row, "share_id"), "保管庫 ID")
            content = row.get("content")
            name = first_text(row, "name", "vault_name")
            if not name and isinstance(content, dict):
                name = first_text(content, "name", "title")
            vaults[share] = name or f"保管庫 {share[:8]}"
        return vaults

    def listing(self, vaults, state):
        if not vaults:
            return {}
        if self.full_list_flag is None:
            help_text = self.run("item", "list", "--help")
            self.full_list_flag = ("--show-secrets",) if b"--show-secrets" in help_text else ()
        items = {}
        for index, (share, name) in enumerate(vaults.items(), 1):
            self.progress(f"ログイン項目を読み込み中…  保管庫 {index}/{len(vaults)}")
            payload = self.json("item", "list", f"--share-id={share}",
                                "--filter-type", "login", "--filter-state", state, *self.full_list_flag)
            for row in records(payload, "items"):
                item = login_item(row, share, name)
                if item.key in items:
                    raise LiveError("CLI が重複した識別子を返しました。")
                reported = row.get("state")
                if isinstance(reported, str) and reported.lower() in ("active", "trashed"):
                    if reported.lower() != state:
                        raise LiveError("CLI の状態フィルターを確認できません。")
                items[item.key] = item
        return items

    def supports_writes(self):
        for command in ("trash", "untrash"):
            self.progress(f"CLI の {command} 機能を確認しています…")
            try:
                help_text = self.run("item", command, "--help")
            except LiveError:
                return False
            if b"--share-id" not in help_text or b"--item-id" not in help_text:
                return False
        return True

    def supports_move(self):
        self.progress("CLI の保管庫・フォルダ移動機能を確認しています…")
        try:
            help_text = self.run("item", "move", "--help")
        except LiveError:
            return False
        return all(flag in help_text for flag in
                   (b"--from-share-id", b"--to-share-id", b"--to-folder-id", b"--to-share-root"))

    def supports_update(self):
        self.progress("CLI の URL 更新機能を確認しています…")
        try:
            help_text = self.run("item", "update", "--help")
        except LiveError:
            return False
        return all(flag in help_text for flag in (b"--share-id", b"--item-id", b"--field"))

    def folder_tree(self, share):
        rows = records(self.json("folder", "list", f"--share-id={share}"), "folders")
        names = {}
        parents = {}
        for row in rows:
            key = checked_id(first_text(row, "id", "folder_id"), "フォルダ ID")
            content = row.get("content")
            name = first_text(row, "name", "title", "folder_name")
            if not name and isinstance(content, dict):
                name = first_text(content, "name", "title")
            names[key] = name or key
            parents[key] = first_text(row, "parent_id", "parent_folder_id")
        paths = {}
        for key, name in names.items():
            parts = [name]
            seen = {key}
            parent = parents[key]
            while parent in names and parent not in seen:
                seen.add(parent)
                parts.append(names[parent])
                parent = parents[parent]
            paths[key] = " / ".join(reversed(parts))
        return {key: {"name": names[key], "parent": parents[key], "path": paths[key]}
                for key in names}

    def folders(self, share):
        paths = {"": "保管庫の直下"}
        paths.update({key: node["path"] for key, node in self.folder_tree(share).items()})
        return paths

    def move_kept(self, item, vaults, destination, folder, folder_name):
        if self.vaults() != vaults or self.folders(destination).get(folder) != folder_name:
            raise LiveError("移動先が変わりました。再読込してください。")
        source = item.key[0]
        relevant = {key: vaults[key] for key in {source, destination}}
        current = self.listing(relevant, "active")
        if current.get(item.key) != item:
            raise LiveError("項目が変更されました。再読込してください。")
        if destination == source and folder == item.folder:
            return MoveResult(item, True, "既に指定の場所にあります。")

        def move(target, *args):
            output = self.run("item", "move", f"--from-share-id={target.key[0]}",
                              f"--item-id={target.key[1]}", *args,
                              reason="Move a retained login to the user's confirmed destination")
            try:
                return checked_id(output.decode("utf-8").strip(), "移動後の項目 ID")
            except UnicodeError:
                raise LiveError("移動後の項目 ID を読み取れません。") from None

        def check_move(key, expected_folder, previous=None):
            for pause in (0, 0.4, 1.0):
                time.sleep(pause)
                updated = self.listing(relevant, "active")
                found = updated.get(key)
                if (found and found.folder == expected_folder and
                        (found.title, found.email, found.username, found.hosts, found.passkeys, found.urls) ==
                        (item.title, item.email, item.username, item.hosts, item.passkeys, item.urls) and
                        (previous is None or previous not in updated)):
                    return found
            raise LiveError("移動先を確認できません。")

        try:
            if destination != source:
                new_id = move(item, f"--to-share-id={destination}")
                if (destination, new_id) in current:
                    raise LiveError("移動先の項目 ID が既に存在します。")
                item = check_move((destination, new_id), "", item.key)
        except LiveError:
            return MoveResult(None, False,
                              "保管庫間の移動結果が未確認です。再読込して移動元と移動先を確認してください。")
        if item.folder != folder:
            try:
                if self.folders(destination).get(folder) != folder_name:
                    raise LiveError("フォルダが変更されました。")
                destination_args = (f"--to-folder-id={folder}",) if folder else ("--to-share-root",)
                if move(item, *destination_args) != item.key[1]:
                    raise LiveError("移動後の項目 ID が一致しません。")
                item = check_move(item.key, folder)
            except LiveError:
                location = f"保管庫「{vaults[destination]}」への移動は確認済みです。" if source != destination else ""
                return MoveResult(item if source != destination else None, False,
                                  location + "フォルダへの移動結果が未確認です。再読込して確認してください。")
        return MoveResult(item, True, f"移動を確認しました。{vaults[destination]} / {folder_name}")

    def merge_urls(self, keeper, sources, vaults, selected_urls=None):
        """Merge reviewed duplicate URLs into one kept login and verify the saved field."""
        if not self.supports_update():
            raise LiveError("この CLI ではログイン項目の URL 更新を利用できません。")
        if self.vaults() != vaults:
            raise LiveError("保管庫の一覧が変わりました。再読込してください。")
        relevant = {key: vaults[key] for key in {keeper.key[0], *(i.key[0] for i in sources)}}
        current = self.listing(relevant, "active")
        if current.get(keeper.key) != keeper or any(current.get(i.key) != i for i in sources):
            raise LiveError("項目が変更されました。再読込して確認してください。")
        available = tuple(dict.fromkeys(url for item in sources for url in item.urls))
        requested = available if selected_urls is None else tuple(dict.fromkeys(selected_urls))
        if any(url not in available for url in requested):
            raise LiveError("選んだ URL を元の項目で確認できません。再読込してください。")
        combined = tuple(dict.fromkeys((*keeper.urls, *requested)))
        if any("," in url for url in combined):
            raise LiveError("URL にカンマが含まれるため、CLI の形式では安全に統合できません。")
        if not combined:
            raise LiveError("統合できる URL がありません。")
        if combined == keeper.urls:
            return keeper, "既にすべての URL が残す項目に登録されています。"
        failure = False
        try:
            self.run("item", "update", f"--share-id={keeper.key[0]}",
                     f"--item-id={keeper.key[1]}", "--field", f"urls={', '.join(combined)}",
                     reason="Merge reviewed login URLs into the selected keeper")
        except LiveError:
            failure = True
        for pause in (0, 0.4, 1.0):
            time.sleep(pause)
            found = self.listing({keeper.key[0]: vaults[keeper.key[0]]}, "active").get(keeper.key)
            if found and found.urls == combined:
                return found, "CLI はエラーを返しましたが、URL の保存を確認しました。" if failure else "URL の保存を確認しました。"
        return None, "URL の保存を確認できません。Proton Pass で状態を確認してください。"


    def change(self, targets, keepers, vaults, restore=False):
        """Stop at the first unverified mutation. Always check a failed command's effect."""
        if not self.supports_writes():
            raise LiveError("この CLI ではゴミ箱への移動と復元を利用できません。")
        if self.vaults() != vaults:
            raise LiveError("保管庫の一覧が変わりました。再読込してください。")
        before, after = ("trashed", "active") if restore else ("active", "trashed")
        command = "untrash" if restore else "trash"
        reason = "Restore a login selected by the user" if restore else "Trash a reviewed duplicate login"
        verified = []
        for target in targets:
            relevant = {key: vaults[key] for key in {target.key[0], *(k.key[0] for k in keepers)}}
            marked = {target.key[0]: vaults[target.key[0]]}
            try:
                current = self.listing(relevant, before)
                if current.get(target.key) != target or any(current.get(i.key) != i for i in keepers):
                    return verified, "項目が変更されました。再読込して確認してください。"
                failure = False
                try:
                    self.run("item", command, f"--share-id={target.key[0]}",
                             f"--item-id={target.key[1]}", reason=reason)
                except LiveError:
                    failure = True
                for pause in (0, 0.4, 1.0):
                    time.sleep(pause)
                    source = self.listing(relevant, before)
                    destination = self.listing(marked, after)
                    if target.key not in source and target.key in destination:
                        verified.append(target)
                        if any(source.get(i.key) != i for i in keepers):
                            return verified, "残す項目の状態が変わったため、処理を停止しました。"
                        break
                else:
                    return verified, "移動結果が未確認です。公式アプリまたは再読込で状態を確認してください。"
                if failure:
                    return verified, "CLI がエラーを返しました。上記の件数は状態を確認できた項目です。"
            except LiveError:
                return verified, "状態を確認できません。公式アプリまたは再読込で確認してください。"
        return verified, ""

def locate_pass_cli():
    for command in ("pass-cli.exe", "pass-cli"):
        found = shutil.which(command)
        if found and Path(found).is_file():
            return found
    local = os.environ.get("LOCALAPPDATA")
    candidates = []
    if local:
        candidates.extend([
            Path(local) / "Programs" / "ProtonPass" / "pass-cli.exe",
            Path(local) / "Programs" / "Proton Pass CLI" / "pass-cli.exe",
            Path(local) / "Programs" / "pass-cli" / "pass-cli.exe",
            Path(local) / "Programs" / "ProtonPass" / "pass-cli.exe",
            Path(local) / "Proton Pass CLI" / "pass-cli.exe",
        ])
    candidates.extend([
        Path(sys.executable).parent / "pass-cli.exe",
        Path(sys.executable).parent / "pass-cli",
    ])
    return next((str(path) for path in candidates if path.is_file()), None)


