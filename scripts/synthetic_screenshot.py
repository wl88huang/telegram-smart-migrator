"""Render the review view with synthetic data and without connecting to Telegram."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from travel_migrator.classify import Classifier
from travel_migrator.engine import Engine
from travel_migrator.gui import Window
from travel_migrator.model import Message, Peer
from travel_migrator.store import Store


def main():
    app = QApplication([])
    with TemporaryDirectory() as folder:
        root = Path(folder)
        store = Store(root / "example.sqlite")
        window = Window(store, root)
        api = SimpleNamespace(account=501)
        classifier = Classifier()
        engine = Engine(api, store, classifier)
        window.engine = engine
        source = Peer(-1000000000041, "合成範例來源", broadcast=True)
        target = Peer(-1000000000042, "合成範例目的地", forum=True)
        date = "2025-07-01T00:00:00+00:00"
        items = [
            Message(1, date, "京阪五日行程"),
            Message(2, date, "北京 → 東京（首爾轉機）"),
            Message(3, date, "旅遊攻略", evidence={"PDF": "#日本 #北海道"}, media={"name": "fixture.pdf"}),
            Message(4, date, "부산 맛집"),
            Message(5, date, "#東京 #釜山"),
            Message(6, date, "河口湖富士山景點"),
            Message(7, date, "東京 住宿"),
            Message(8, date, "信用卡 刷卡回饋"),
        ]
        store.ingest(engine.scope(source), [(msg, classifier.classify([msg])) for msg in items])
        window.source.addItem(source.title, source)
        window.target.addItem(target.title, target)
        window.refresh_preview()
        window.tabs.setCurrentIndex(1)
        window.status.setText("合成範例：8 則訊息，尚未執行 Telegram 複製")
        window.resize(1200, 760)
        window.show()
        app.processEvents()
        window.table.selectRow(4)
        app.processEvents()
        screenshot = ROOT / "docs" / "screenshots" / "synthetic-review.png"
        if not window.grab().save(str(screenshot)):
            raise OSError("Could not save synthetic screenshot")
        window.close()
        store.db.close()


if __name__ == "__main__":
    main()
