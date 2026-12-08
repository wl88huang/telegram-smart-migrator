import os
import tempfile
import unittest
from pathlib import Path

from test_engine import SOURCE, TEST_SOURCE, TEST_TARGET, EmptyGazetteer, FakeTelegram

from travel_migrator.classify import Classifier
from travel_migrator.engine import Engine
from travel_migrator.model import TEST
from travel_migrator.store import Store


class PairOptionsGUI(unittest.TestCase):
    def test_switching_source_and_destination_preserves_independent_settings(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        from travel_migrator.gui import Window
        from travel_migrator.reclass_dialog import ReclassDialog

        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            store = Store(path / "example.sqlite")
            window = Window(store, path)
            api = FakeTelegram()
            window.engine = Engine(api, store, Classifier(EmptyGazetteer()))
            for peer in (TEST_SOURCE, SOURCE):
                window.source.addItem(peer.title, peer)
            window.target.addItem(TEST_TARGET.title, TEST_TARGET)
            window.topic_mode.setCurrentIndex(window.topic_mode.findData("geo"))
            window.topic_min.setValue(3)
            window.source.setCurrentIndex(1)
            self.assertEqual((window.topic_mode.currentData(), window.topic_min.value()), ("geo-kind", 1))
            window.topic_mode.setCurrentIndex(window.topic_mode.findData("kind"))
            window.topic_min.setValue(4)
            window.source.setCurrentIndex(0)
            self.assertEqual((window.topic_mode.currentData(), window.topic_min.value()), ("geo", 3))
            store.run(window.engine.pair(TEST_SOURCE, TEST_TARGET), TEST)
            dialog = ReclassDialog(window, TEST_SOURCE, TEST_TARGET, set())
            self.assertFalse(dialog.ask_remove.isChecked())
            self.assertFalse(dialog.execute_button.isEnabled())
            dialog.close()
            window.close()
            store.db.close()
            app.processEvents()
