import csv
import ipaddress
import json
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent


@lru_cache(maxsize=1)
def suffix_rules():
    with zipfile.ZipFile(HERE / "public_suffix_list.dat") as archive:
        # Java's archived PSL prefixes each rule with an ICANN/private marker.
        return {
            line[1:].decode("utf-8")
            for name in archive.namelist()
            for line in archive.read(name).splitlines()
            if line and line[0] in (0, 1)
        }


def hostname(value):
    try:
        text = value.strip()
        url = urlsplit(text if "://" in text or text.startswith("//") else "//" + text)
        if url.scheme.lower() not in ("", "https", "http") or not url.hostname:
            return ""
        host = url.hostname.rstrip(".")
        try:
            return ipaddress.ip_address(host).compressed
        except ValueError:
            encoded = host.encode("idna").decode("ascii").lower()
            if len(encoded) <= 253 and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in encoded.split(".")
            ):
                return encoded
    except (ValueError, UnicodeError):
        pass
    return ""


@lru_cache(maxsize=4096)
def domain(host):
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = host.split(".")
    try:
        decoded = [label.encode("ascii").decode("idna").lower() for label in labels]
    except UnicodeError:
        return host
    rules = suffix_rules()
    length = 1
    for index in range(len(labels)):
        suffix = ".".join(decoded[index:])
        if "!" + suffix in rules:
            length = len(labels) - index - 1
            break
        if suffix in rules or (index and "*." + suffix in rules):
            length = max(length, len(labels) - index + ("*." + suffix in rules and index > 0))
    return ".".join(labels[-(length + 1):])


def hosts_from(value):
    if isinstance(value, str):
        value = value.strip()
        if value.startswith('["') or value == "[]":
            try:
                value = json.loads(value)
            except ValueError:
                value = []
        else:
            value = re.split(r"[\r\n]+|[,;]\s*(?=https?://)|\s+(?=https?://)", value)
    return tuple(sorted({host for url in value if isinstance(url, str) and (host := hostname(url))}))


@dataclass(frozen=True)
class Item:
    key: tuple[str, str]
    title: str
    email: str
    username: str
    hosts: tuple[str, ...]
    origin: str
    version: str = ""
    passkeys: str = "不明"
    folder: str = ""

    def accounts(self):
        values = {self.email, self.username} - {""}
        return {
            value.rsplit("@", 1)[0] + "@" + value.rsplit("@", 1)[1].lower()
            if "@" in value else value
            for value in values
        }


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(source, strict=True)
        headers = next(reader, [])
        columns = {re.sub(r"[\s-]+", "_", name.strip().lower()): i
                   for i, name in enumerate(headers)}
        urls = [columns[k] for k in
                ("url", "urls", "website", "websites", "uri", "uris") if k in columns]
        emails = [columns[k] for k in ("email", "email_address", "mail") if k in columns]
        users = [columns[k] for k in ("username", "user_name", "login", "login_name") if k in columns]
        if not urls or not (emails or users):
            raise ValueError("CSV に URL と、メールまたはユーザー名の列が必要です。")
        items = []
        while True:
            line = reader.line_num + 1
            row = next(reader, None)
            if row is None:
                return items
            if not row:
                continue
            if len(row) != len(headers):
                raise ValueError(f"CSV {line} 行目の列数がヘッダーと一致しません。")

            def cell(*names):
                return next((row[columns[name]].strip() for name in names
                             if name in columns and row[columns[name]].strip()), "")

            if cell("type", "item_type").lower() not in ("", "login"):
                continue
            email = next((row[i].strip() for i in emails if row[i].strip()), "")
            user = next((row[i].strip() for i in users if row[i].strip()), "")
            hosts = tuple(sorted({host for i in urls for host in hosts_from(row[i])}))
            flag = cell("has_passkey", "has_passkeys", "passkey_count").lower()
            status = "不明"
            if flag in ("yes", "true") or (flag.isascii() and flag.isdecimal() and flag.lstrip("0")):
                status = "あり"
            elif flag in ("no", "false") or (flag and set(flag) == {"0"}):
                status = "なし"
            items.append(Item(("csv", str(line)), cell("name", "title", "item_name"),
                              email, user, hosts, f"CSV {line} 行", passkeys=status))


def passkey_status(values):
    if isinstance(values, list):
        return "あり" if values else "なし"
    return "不明"


def read_export(path):
    path = Path(path)
    if path.suffix.lower() == ".csv":
        return read_csv(path)
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            matches = [entry for entry in archive.infolist()
                       if entry.filename in ("Proton Pass/data.json", "data.json")]
            if len(matches) != 1 or matches[0].file_size > 128 * 1024 * 1024:
                raise ValueError("ZIP 内の JSON を開けません。非暗号化エクスポートを選択してください。")
            with archive.open(matches[0]) as source:
                data = json.load(source)
    else:
        with path.open(encoding="utf-8-sig") as source:
            data = json.load(source)
    if not isinstance(data, dict) or not isinstance(data.get("vaults"), dict):
        raise ValueError("Proton Pass のエクスポート形式ではありません。")
    items = []
    for vault in data["vaults"].values():
        for record in vault["items"]:
            item = record["data"]
            if record.get("state") != 1 or item.get("type") != "login":
                continue
            login = item["content"]
            number = str(len(items) + 1)
            items.append(Item(("export", number), item["metadata"].get("name", ""),
                              (login.get("itemEmail") or "").strip(),
                              (login.get("itemUsername") or "").strip(),
                              hosts_from(login.get("urls") or []), vault.get("name", ""),
                              passkeys=passkey_status(login.get("passkeys"))))
    return items


def groups_for(items):
    groups = defaultdict(list)
    for item in items:
        domains = {domain(host) for host in item.hosts}
        for site in domains:
            for account in item.accounts():
                groups[site, account].append(item)
    return {key: members for key, members in sorted(groups.items()) if len(members) > 1}


def plan(groups, choices):
    targets = {}
    keepers = {}
    for (site, account), members in groups.items():
        selected = [item for item in members if choices.get(item.key) == "remove"]
        if not selected:
            continue
        kept = [item for item in members if choices.get(item.key) == "keep"]
        if not kept:
            raise ValueError(f"{site} / {account} で「残す」を選んでください。")
        for item in selected:
            targets[item.key] = item
        for item in kept:
            keepers[item.key] = item
    return list(targets.values()), list(keepers.values())


def export_report(path, groups, choices):
    def safe(value):
        if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
            return "'" + value
        return value

    plan(groups, choices)
    with Path(path).open("x", encoding="utf-8-sig", newline="") as target:
        writer = csv.writer(target)
        writer.writerow(["登録可能ドメイン", "一致したアカウント", "件数", "CSV行番号",
                         "タイトル", "元URLのホスト名", "パスキー", "選択"])
        for (site, account), members in groups.items():
            for item in members:
                choice = {"keep": "残す", "remove": "除外候補"}.get(choices.get(item.key), "保留")
                writer.writerow([safe(site), safe(account), len(members),
                                 item.key[1] if item.key[0] == "csv" else "",
                                 safe(item.title), safe(" | ".join(item.hosts)), item.passkeys, choice])

