import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from . import VERSION


def local_root():
    fallback = Path.home() / ".local" / "share"
    root = Path(os.environ.get("LOCALAPPDATA") or fallback) / "TelegramTravelMigrator"
    root.mkdir(parents=True, exist_ok=True)
    return root


def ocr_check(device):
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont

    from .extract import OCR
    from .storage import Locations
    models = Locations(local_root()).path("models")
    models.mkdir(parents=True, exist_ok=True)
    engine = OCR("英文", device, models)
    image = Image.new("RGB", (780, 200), "white")
    font_path = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"
    font = ImageFont.truetype(str(font_path), size=86) if font_path.is_file() else ImageFont.load_default(size=86)
    ImageDraw.Draw(image).text((30, 42), "Travel Busan", fill="black", font=font)
    words = engine.read(np.asarray(image))
    result = {
        "辨識文字": words,
        "實際裝置": "CUDA" if engine.gpu else "CPU",
        "文字相符": "busan" in words.casefold(),
    }
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["文字相符"] and (device != "CUDA" or engine.gpu) else 1


def qt_main(self_check):
    from PySide6 import __version__ as qt_version
    from PySide6.QtCore import QLockFile, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox
    from qasync import QEventLoop

    from .gui import Window
    from .storage import Locations
    from .store import Store

    app = QApplication([sys.argv[0]])
    root = None
    temporary = TemporaryDirectory() if self_check else None
    try:
        root = Path(temporary.name) if temporary else local_root()
        lock = QLockFile(str(root / "instance.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            QMessageBox.warning(None, "程式已執行", "目前已有一個執行個體使用此本機資料。")
            return 1
        try:
            locations = Locations(root)
            database = locations.path("database")
            if not database.is_file() and ("database" in locations.overrides or any(root.glob("*.session"))):
                QMessageBox.warning(None, "找不到搬移資料庫", "請恢復原有 SQLite 或重新連接本機磁碟，再啟動工具。")
                return 1
            store = Store(database)
        except (OSError, ValueError):
            QMessageBox.warning(None, "本機設定無法開啟", "請檢查位置設定與資料夾權限。")
            return 1
        loop = QEventLoop(app)
        asyncio.set_event_loop(loop)
        window = Window(store, root, locations)
        window.show()
        with loop:
            if self_check:
                assert window.tabs.count() == 3
                assert window.dry_button.isEnabled() and not window.live_button.isEnabled()
                assert not window.archive.isChecked()
                print(json.dumps({"Qt": qt_version, "平台": app.platformName(), "GUI": "啟動與安全預設相符"},
                                 ensure_ascii=False))
                QTimer.singleShot(300, app.quit)
            app.aboutToQuit.connect(loop.stop)
            loop.run_forever()
            if window.api and window.api.client.is_connected():
                async def disconnect_client():
                    await window.api.client.disconnect()
                loop.run_until_complete(disconnect_client())
        store.db.close()
        lock.unlock()
        return 0
    finally:
        if temporary:
            temporary.cleanup()


def main():
    parser = argparse.ArgumentParser(description=f"Telegram Travel Migrator V{VERSION}")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--self-check", action="store_true", help="驗收 GUI 啟動，不連線 Telegram")
    options.add_argument("--ocr-check", choices=["CPU", "CUDA"], help="執行真實 OCR 模型驗收")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if args.ocr_check:
        try:
            return ocr_check(args.ocr_check)
        except Exception as exc:
            print(f"OCR 驗收失敗（{type(exc).__name__}）。")
            return 1
    return qt_main(args.self_check)


if __name__ == "__main__":
    raise SystemExit(main())
