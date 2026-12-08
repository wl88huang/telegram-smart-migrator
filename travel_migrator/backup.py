import errno
import json
import shutil
import time
from pathlib import Path

from .storage import atomic_json, digest

RESERVE = 8 * 1024 * 1024


class DiskFull(ValueError):
    def __init__(self):
        super().__init__("備份已安全停止，磁碟可用空間不足。釋放空間後可接續此備份。")


def free_after_path(path, required=0):
    free = shutil.disk_usage(path).free
    if free < max(0, required) + RESERVE:
        raise DiskFull()
    return free


def disk_error(exc):
    return isinstance(exc, DiskFull) or isinstance(exc, OSError) and (
        exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", 122)} or getattr(exc, "winerror", None) in {39, 112, 1295}
    )


class BackupProgress:
    def __init__(self, folder, identity, known, control, hash_files=True, resume=False):
        self.folder = folder
        self.path = folder / "backup-progress.json"
        self.control = control
        self.hash_files = hash_files
        self.known = known
        self.complete = {}
        self.started = time.monotonic()
        self.initial = 0
        self.identity = list(identity)
        media = folder / "media"
        if media.is_symlink() or self.path.is_symlink():
            raise ValueError("備份資料夾不得以符號連結儲存附件。")
        if resume:
            if not (folder / "未完成.txt").is_file():
                raise ValueError("只可接續標示未完成的備份。")
            status = json.loads(self.path.read_text(encoding="utf-8"))
            if self.identity != status["work"]:
                raise ValueError("這個備份與目前帳號、來源或附件清單不同。")
            self.hash_files = status["sha256"]
            for record in status["files"]:
                mid = record["來源 ID"]
                if mid not in known or record["狀態"] != "已備份":
                    continue
                p = Path(record["檔案"])
                if p.parent != Path("media") or not p.name.startswith(f"{mid}."):
                    raise ValueError("備份記錄的附件路徑不合法。")
                path = folder / p
                if (path.is_symlink() or not path.is_file() or path.stat().st_size != record["大小"]
                        or self.hash_files and digest(path) != record.get("SHA-256")):
                    raise ValueError("既有備份附件未通過驗證，未覆寫檔案。")
                self.complete[mid] = record
            self.initial = self.bytes()
        elif self.path.exists():
            raise ValueError("已有備份進度檔，請選擇接續備份。")
        self.total_bytes = sum(msg.media.get("size") or 0 for msg in known.values())
        self.unknown = any(not msg.media.get("size") for msg in known.values())
        media.mkdir(exist_ok=resume)
        self.save()

    def save(self):
        atomic_json(self.path, {"work": self.identity, "sha256": self.hash_files, "files": list(self.complete.values())})

    def bytes(self):
        return sum(record.get("大小", 0) for record in self.complete.values())

    def show(self, name="", written=0, expected=0, free=None):
        downloaded = self.bytes() + written
        duration = max(time.monotonic() - self.started, 0.01)
        rate = max(0, downloaded - self.initial) / duration
        total = "未知" if self.unknown else f"{self.total_bytes:,} B"
        eta = ("未知" if self.unknown or not rate else f"{max(0, round((self.total_bytes - downloaded) / rate))} 秒")
        detail = (f"附件 {len(self.complete)}/{len(self.known)}｜{downloaded:,} B／{total}｜"
                  f"{rate / (1024**2):.1f} MiB/s｜剩餘 {eta}｜已用 {int(duration)} 秒")
        if free is not None:
            detail += f"｜磁碟可用 {free / (1024**3):.2f} GiB"
        if name:
            detail += f"｜{name}，{written:,} B／{f'{expected:,} B' if expected else '未知'}"
        estimate = written / expected if expected else 0.0
        percent = int(min(100, (len(self.complete) + estimate) * 100 / max(1, len(self.known))))
        self.control.update(percent, detail)
