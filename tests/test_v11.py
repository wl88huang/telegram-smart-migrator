import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from test_engine import DATE, TEST_SOURCE, TEST_TARGET, FakeTelegram, fixture

from travel_migrator.backup import DiskFull
from travel_migrator.classify import Classifier
from travel_migrator.engine import Cancelled, Control, Engine
from travel_migrator.model import PENDING, Classification, Message
from travel_migrator.semantic import LocalSemantic
from travel_migrator.storage import Locations
from travel_migrator.store import Store


def benchmark(classifier=None):
    classifier = classifier or Classifier()
    cases = json.loads(Path(__file__).with_name("classification_cases.json").read_text(encoding="utf-8"))
    outcomes = []
    for case in cases:
        messages = [Message(i, DATE, **{
            key: value for key, value in entry.items() if key in {"text", "evidence", "links"}
        }) for i, entry in enumerate(case.get("entries", [case]), 1)]
        outcomes.append((case["id"], case["expected"], classifier.classify(messages).topic))
    return outcomes


class QualityTests(unittest.TestCase):
    def test_classification_on_labeled_synthetic_corpus(self):
        rows = benchmark()
        wrong = [(key, expected, actual) for key, expected, actual in rows if actual != PENDING and actual != expected]
        known = sum(expected != PENDING for _, expected, _ in rows)
        right = sum(expected == actual and expected != PENDING for _, expected, actual in rows)
        self.assertLessEqual(len(wrong), 1, wrong)
        self.assertGreaterEqual(right / known, 0.85, rows)

    def test_embedded_type_never_overrides_geographic_conflict(self):
        with tempfile.TemporaryDirectory() as folder:
            model = LocalSemantic(Path(folder), "CPU")
            text = [Message(1, DATE, "a synthetic indirect lengthy travel description")]
            with patch.object(model, "vectors", return_value=[0.1, 0.93, *([0.1] * 7)]) as vector:
                self.assertEqual(model.suggest(Classification(), text).topic, "住宿")
                self.assertEqual(model.suggest(Classification(reasons=("地點證據互相矛盾",)), text).topic, PENDING)
                self.assertEqual(vector.call_count, 1)

    def test_storage_transfer_with_sqlite_and_existing_file_guard(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "app"
            root.mkdir()
            storage = Locations(root)
            original = storage.path("database")
            store = Store(original)
            store.ingest((1, 41), [(Message(1, DATE, "fixture"), Classification())])
            new = Path(folder) / "local" / "moved.sqlite"
            storage.switch("database", str(new), store)
            self.assertTrue(original.is_file())
            self.assertEqual(Locations(root).path("database"), new)
            moved = Store(new)
            self.assertEqual(moved.message((1, 41), 1).text, "fixture")
            moved.db.close()
            with self.assertRaises(ValueError):
                storage.switch("database", "//fixture-server/private/state.sqlite", store)
            with self.assertRaises(FileExistsError):
                storage.switch("database", str(original), store)
            store.db.close()

    def test_v10_database_is_opened_in_place_without_losing_send_status(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "v10.sqlite"
            old = sqlite3.connect(path)
            old.executescript("""
                CREATE TABLE scans (account INTEGER, source INTEGER, high INTEGER, ready INTEGER,
                                    PRIMARY KEY(account,source));
                CREATE TABLE sends (
                    account INTEGER, source INTEGER, target INTEGER, id INTEGER, random INTEGER,
                    topic INTEGER, status TEXT, dest INTEGER, note TEXT, result TEXT, baseline INTEGER,
                    attempted INTEGER, snapshot TEXT, sent_category TEXT, PRIMARY KEY(account,source,target,id)
                );
                INSERT INTO scans VALUES (1,41,121,1);
                INSERT INTO sends VALUES (1,41,42,110,1234,150,'sent',191,'',NULL,0,0,NULL,'測試');
            """)
            old.close()
            store = Store(path)
            self.assertEqual(store.scan_state((1, 41)), (121, 1))
            self.assertEqual(store.deliveries((1, 41, 42), [110])[0]["dest"], 191)
            store.cache_ocr((1, 41), "fixture", "OCR text")
            self.assertEqual(store.ocr((1, 41), "fixture"), "OCR text")
            store.db.close()

    def test_dry_report_does_not_interpret_html_or_formulas(self):
        from travel_migrator.report import write_dry_run
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            write_dry_run(directory, {"明細": [{"來源 ID": 8, "狀態": "失敗", "原因": "=<script>bad</script>"}]})
            self.assertNotIn("<script>", (directory / "dry-run.html").read_text(encoding="utf-8"))
            self.assertIn("'=", (directory / "dry-run.csv").read_text(encoding="utf-8-sig"))

    def test_models_copied_and_existing_directory_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "app"
            root.mkdir()
            storage = Locations(root)
            source = storage.path("models")
            source.mkdir()
            (source / "fixture.dat").write_bytes(b"test")
            new = Path(folder) / "new-models"
            storage.switch("models", str(new))
            self.assertEqual((new / "fixture.dat").read_bytes(), b"test")
            self.assertEqual((source / "fixture.dat").read_bytes(), b"test")
            with self.assertRaises(ValueError):
                storage.switch("models", str(source))


class V11EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = Store(self.folder / "fixture.sqlite")
        self.addCleanup(self.store.db.close)
        self.api = FakeTelegram()
        self.engine = Engine(self.api, self.store, await asyncio.to_thread(Classifier))
        self.api.put(TEST_SOURCE, *fixture())

    async def test_date_ranges_and_true_incremental_scan(self):
        self.api.put(TEST_SOURCE, Message(5, "2021-06-01T00:00:00+00:00", "東京住宿"))
        end = datetime(2023, 1, 1, tzinfo=UTC)
        self.assertEqual(await self.engine.scan(TEST_SOURCE, Control(), start=None, end=end, incremental=True), 1)
        self.assertEqual([msg.id for msg, _, _ in self.engine.rows(TEST_SOURCE)], [5])
        self.assertEqual(await self.engine.scan(TEST_SOURCE, Control(), start=None, incremental=True), 5)
        self.assertEqual(await self.engine.scan(TEST_SOURCE, Control(), start=None, incremental=True), 0)
        self.api.put(TEST_SOURCE, Message(6, DATE, "大阪住宿"))
        self.assertEqual(await self.engine.scan(TEST_SOURCE, Control(), start=None, incremental=True), 1)

    async def test_cancelled_scan_resumes_committed_cursor(self):
        self.api.put(TEST_SOURCE, *(Message(i, DATE, "東京交通") for i in range(5, 52)))
        ctl = Control(lambda percent, _: setattr(ctl, "cancelled", True) if percent and percent > 65 else None)
        with self.assertRaises(Cancelled):
            await self.engine.scan(TEST_SOURCE, ctl, start=None, incremental=True)
        saved = self.store.count(self.engine.scope(TEST_SOURCE))
        self.assertGreaterEqual(saved, 25)
        self.assertLess(saved, 51)
        read = await self.engine.scan(TEST_SOURCE, Control(), start=None, incremental=True)
        self.assertEqual(read + saved, 51)
        self.assertEqual(len(self.engine.rows(TEST_SOURCE)), 51)

    async def test_dry_run_separates_service_protected_and_forwardable_rows(self):
        self.api.put(TEST_SOURCE, Message(5, DATE, service=True, attributes={"系統事件": "MessageActionChannelCreate"}),
                     Message(6, DATE, protected=True))
        await self.engine.scan(TEST_SOURCE, Control())
        dry = await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        self.assertEqual((dry["系統服務"], dry["不可轉傳"], dry["預計新增"]), (1, 1, 4))
        self.assertTrue(any(item["原因"] == "MessageActionChannelCreate" for item in dry["明細"]))
        self.assertFalse(self.api.writes)

    async def test_ocr_cache_avoids_download_and_clear_rebuilds(self):
        media = {"kind": "document", "id": 710, "name": "fixture.jpg", "mime": "image/jpeg", "size": 3}
        self.api.put(TEST_SOURCE, Message(5, DATE, media=media))
        self.api.archive = b"abc"

        class Ocr:
            cache_version = "test-model"
            actual_device = "CPU"

        async def image(_source, _raw, msg):
            self.api.downloads.append(msg.id)
            return b"abc"

        self.api.media_bytes = image
        ocr = Ocr()
        with patch("travel_migrator.engine.attachment_evidence", return_value={"OCR": "fixture text"}):
            await self.engine.scan(TEST_SOURCE, Control(), full=True, media=True, ocr=ocr)
            await self.engine.scan(TEST_SOURCE, Control(), full=True, media=True, ocr=ocr)
            self.assertEqual(self.api.downloads.count(5), 1)
            self.store.clear_ocr(self.engine.scope(TEST_SOURCE))
            await self.engine.scan(TEST_SOURCE, Control(), full=True, media=True, ocr=ocr)
            self.assertEqual(self.api.downloads.count(5), 2)

    async def test_topic_mode_and_minimum_keeps_album_intact(self):
        await self.engine.scan(TEST_SOURCE, Control())
        scope = self.engine.scope(TEST_SOURCE)
        self.store.set_setting(f"topic-mode:{scope}", "country")
        self.store.set_setting(f"topic-min:{scope}", "2")
        rows = self.engine.rows(TEST_SOURCE)
        self.assertEqual([label.topic for msg, label, _ in rows if msg.album], ["日本", "日本"])
        self.assertEqual(rows[0][1].topic, PENDING)

    async def test_album_with_ten_attachments_is_sent_in_order_as_one_request(self):
        for mid in range(5, 13):
            self.api.put(TEST_SOURCE, Message(mid, DATE, album=18, media={"kind": "photo", "id": 3000 + mid}))
        await self.engine.scan(TEST_SOURCE, Control())
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        from travel_migrator.model import TEST
        await self.engine.migrate(
            TEST_SOURCE, TEST_TARGET, TEST, self.engine.confirmation(TEST_SOURCE, TEST_TARGET, TEST),
        )
        self.assertEqual(self.api.forwarded[-1], tuple(range(3, 13)))
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (12, 12, True))

    async def test_backup_resume_checks_previous_attachments(self):
        await self.engine.scan(TEST_SOURCE, Control())
        (self.folder / "未完成.txt").touch()
        first = self.api.backup_media

        async def stop(source, raw, msg, destination, progress):
            if msg.id == 3:
                raise DiskFull()
            return await first(source, raw, msg, destination, progress)

        self.api.backup_media = stop
        with self.assertRaises(DiskFull):
            await self.engine.archive_media(TEST_SOURCE, self.folder, Control())
        self.assertEqual(self.api.downloads, [4])
        self.api.backup_media = first
        result = await self.engine.archive_media(TEST_SOURCE, self.folder, Control(), resume=True)
        self.assertEqual(self.api.downloads.count(4), 1)
        self.assertTrue(all(row["狀態"] == "已備份" for row in result))

    async def test_backup_stops_if_filesystem_has_too_little_space(self):
        from collections import namedtuple
        await self.engine.scan(TEST_SOURCE, Control())
        usage = namedtuple("Usage", "total used free")
        with patch("travel_migrator.backup.shutil.disk_usage", return_value=usage(100, 99, 1)), self.assertRaises(DiskFull):
            await self.engine.archive_media(TEST_SOURCE, self.folder, Control())
        self.assertFalse(self.api.downloads)
