import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

DEFAULTS = {"database": "state.sqlite", "models": "models", "thumbnails": "thumbnails",
            "temp": "temp", "backup": "exports", "reports": "exports"}


def network_path(path):
    if str(path).startswith(("\\\\", "//")):
        return True
    if os.name == "nt":
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 4
    return False


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def atomic_json(path, data):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as output:
        temp = Path(output.name)
        try:
            json.dump(data, output, ensure_ascii=False, indent=2)
        except Exception:
            output.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Locations:
    def __init__(self, root):
        self.root = root
        self.config = root / "locations.json"
        self.overrides = json.loads(self.config.read_text(encoding="utf-8")) if self.config.is_file() else {}

    def path(self, key):
        return Path(self.overrides.get(key, self.root / DEFAULTS[key]))

    def switch(self, key, value, store=None):
        if key not in DEFAULTS:
            raise ValueError("未知的資料類型。")
        dest = Path(value)
        if not dest.is_absolute():
            raise ValueError("請輸入完整的本機路徑或 NAS UNC 路徑。")
        if key == "database" and network_path(dest):
            raise ValueError("運作中的 SQLite 必須放在本機磁碟。")
        if dest.is_symlink():
            raise ValueError("新位置不得為符號連結。")
        dest = dest.resolve()
        source = self.path(key).resolve()
        if dest == source:
            return
        if dest.is_relative_to(source) or source.is_relative_to(dest):
            raise ValueError("來源與新位置不可互相包含。")
        if dest == self.root or any(dest == self.path(other).resolve() for other in DEFAULTS if other != key):
            raise ValueError("請選擇與其他資料類型不同的位置。")
        if key == "database":
            if network_path(dest) or dest.suffix.lower() not in {".sqlite", ".sqlite3", ".db"}:
                raise ValueError("運作中的 SQLite 必須放在本機磁碟，並使用 SQLite 檔名。")
            if store is None:
                raise ValueError("目前沒有資料庫可轉移。")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb"):
                pass
            store.backup(dest)
            with closing(sqlite3.connect(dest)) as saved:
                if saved.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("新資料庫完整性驗證失敗，原始資料仍可使用。")
                for table in ("messages", "sends", "runs", "scans", "scan_ranges", "ocr_cache", "rules"):
                    if saved.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != store.db.execute(
                        f"SELECT count(*) FROM {table}"
                    ).fetchone()[0]:
                        raise ValueError("新資料庫記錄數不符，未切換。")
        elif key in {"models", "thumbnails", "temp"}:
            if dest.exists():
                raise ValueError("請選擇不存在的新資料夾，以免覆寫既有資料。")
            dest.mkdir(parents=True)
            if source.exists() and key != "temp":
                for entry in sorted(source.rglob("*")):
                    if entry.is_symlink():
                        raise ValueError("資料夾含符號連結，未切換。")
                    item = dest / entry.relative_to(source)
                    if entry.is_dir():
                        item.mkdir(exist_ok=True)
                    else:
                        item.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(entry, item)
                        if digest(entry) != digest(item):
                            raise ValueError("檔案雜湊不同，未切換。")
        else:
            # Output locations can be existing folders. Historical reports/backups stay where they are.
            dest.mkdir(parents=True, exist_ok=True)
        updated = {**self.overrides, key: str(dest)}
        atomic_json(self.config, updated)
        self.overrides = updated
