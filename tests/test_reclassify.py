import sqlite3
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from test_engine import (
    DATE,
    TEST_SOURCE,
    TEST_TARGET,
    EmptyGazetteer,
    FakeTelegram,
    fixture,
)

from travel_migrator.classify import Classifier
from travel_migrator.engine import Control, Engine
from travel_migrator.model import TEST, Message
from travel_migrator.reclassify import Reclassifier, counts, history_rows
from travel_migrator.store import Store

PHOTO = Message(5, DATE, "航空公司行李尺寸比較 #行李", media={"kind": "photo", "id": 722, "details": []},
                links=["https://example.invalid/fixture"], entities=[{"_": "MessageEntityHashtag"}])


class ReclassAPI(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.remove_calls = []
        self.closed = set()
        self.remove_problem = ""
        self.removal_rights = True
        self.corrupt = False

    async def reclass_access(self, source, target, *, create=False, remove=False, messages=()):
        await self.preflight(source, target)
        if remove and not self.removal_rights:
            raise ValueError("bad permissions")

    async def topic_info(self, target, ids):
        return {mid: (name, mid in self.closed) for (peer, name), mid in self.topics.items()
                if peer == target.id and mid in ids}

    async def album_members(self, peer, album, known, topic=None):
        return {m.id for m in self.collections[peer.id].values() if m.album == album and (topic is None or m.topic == topic)}

    async def forward(self, source, target, rows):
        before = set(self.collections[target.id])
        try:
            return await super().forward(source, target, rows)
        finally:
            fresh = set(self.collections[target.id]) - before
            for mid in fresh:
                message = self.collections[target.id][mid]
                if message.album:
                    self.put(target, replace(message, album=1000 + min(fresh)))
                if self.corrupt and mid == max(fresh):
                    self.put(target, replace(self.collections[target.id][mid], text="changed"))

    async def _remove_verified_old(self, source, target, permit, guard):
        await self.preflight(source, target)
        if not guard(permit):
            raise ValueError("invalid permit")
        ids = [old for old, *_ in permit.entries]
        self.remove_calls.append((target.id, ids))
        for mid in ids:
            del self.collections[target.id][mid]
        if self.remove_problem == "timeout":
            raise TimeoutError()

    async def forwarded_copies(self, source, target):
        return list(self.collections[target.id].values())


class ReclassTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root / "state.sqlite"
        self.store = Store(self.path)
        self.api = ReclassAPI()
        self.api.put(TEST_SOURCE, *fixture(), PHOTO)
        self.setup_engine()
        await self.engine.scan(TEST_SOURCE, Control())
        self.engine.assign(TEST_SOURCE, [PHOTO.id], "待分類")
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET, TEST,
                                  self.engine.confirmation(TEST_SOURCE, TEST_TARGET, TEST))
        self.api.topics[(TEST_TARGET.id, "工具")] = 700
        self.old = self.record(PHOTO.id)["dest"]

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def setup_engine(self):
        self.engine = Engine(self.api, self.store, Classifier(EmptyGazetteer()))
        self.reclass = Reclassifier(self.engine)
        self.pair = self.engine.pair(TEST_SOURCE, TEST_TARGET)

    def record(self, mid):
        return self.store.deliveries(self.pair, [mid])[0]

    async def prepare(self, *ids, topic=700, name="工具"):
        return await self.reclass.prepare(TEST_SOURCE, TEST_TARGET, ids, topic, name, Control())

    async def execute(self, *ids, topic=700, name="工具", ask=False):
        key, _ = await self.prepare(*ids, topic=topic, name=name)
        op = await self.reclass.begin(TEST_SOURCE, TEST_TARGET, key, Control(), confirmed=True, ask_remove=ask)
        return op

    async def cleanup(self, op):
        return await self.reclass.prepare_cleanup(TEST_SOURCE, TEST_TARGET, op["id"], Control())

    async def remove(self, key, confirmed=True):
        return await self.reclass.remove(TEST_SOURCE, TEST_TARGET, key, Control(), confirmed=confirmed)

    async def test_image_to_existing_tools_preserves_text_and_history(self):
        op = await self.execute(PHOTO.id)
        self.assertEqual(counts(op)["成功重新分類數量"], 1)
        self.assertEqual(counts(op)["舊副本保留數量"], 1)
        row = self.record(PHOTO.id)
        self.assertEqual((row["sent_category"], row["topic"]), ("工具", 700))
        copy = self.api.collections[TEST_TARGET.id][row["dest"]]
        self.assertEqual((copy.text, copy.entities, copy.media, copy.links), (PHOTO.text, PHOTO.entities, PHOTO.media, PHOTO.links))
        self.assertIn(self.old, self.api.collections[TEST_TARGET.id])
        self.assertEqual(history_rows(op)[0]["原目的地訊息 ID"], self.old)
        self.assertEqual(self.store.total_sent(self.pair), 5)
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (5, 5, True))

    async def test_readback_after_removal_detects_later_external_changes(self):
        op = await self.execute(PHOTO.id)
        key, _, _ = await self.cleanup(op)
        await self.remove(key)
        result = await self.reclass.verify_current(TEST_SOURCE, TEST_TARGET, op["id"], Control())
        self.assertEqual(result[0]["問題"], [])
        primary = self.record(PHOTO.id)["dest"]
        self.api.put(TEST_TARGET, replace(self.api.collections[TEST_TARGET.id][primary], text="手動編輯"))
        result = await self.reclass.verify_current(TEST_SOURCE, TEST_TARGET, op["id"], Control())
        self.assertTrue(result[0]["問題"])

    async def test_new_topic_created_only_on_confirmed_execution(self):
        key, _ = await self.prepare(PHOTO.id, topic=None, name="尺寸對照")
        self.assertNotIn((TEST_TARGET.id, "尺寸對照"), self.api.topics)
        with self.assertRaises(ValueError):
            await self.reclass.begin(TEST_SOURCE, TEST_TARGET, key, Control())
        op = await self.reclass.begin(TEST_SOURCE, TEST_TARGET, key, Control(), confirmed=True)
        self.assertEqual(self.record(PHOTO.id)["topic"], self.api.topics[(TEST_TARGET.id, "尺寸對照")])
        self.assertEqual(counts(op)["成功重新分類數量"], 1)

    async def test_selected_album_member_expands_entire_batch_and_removes_atomically(self):
        album = [self.record(mid)["dest"] for mid in (3, 4)]
        op = await self.execute(4, PHOTO.id)
        self.assertEqual(self.api.forwarded[-2:], [(3, 4), (5,)])
        key, preview, issues = await self.cleanup(op)
        self.assertFalse(issues)
        self.assertEqual(preview[0]["舊副本"], album)
        removed = await self.remove(key)
        self.assertEqual(self.api.remove_calls, [(TEST_TARGET.id, album), (TEST_TARGET.id, [self.old])])
        self.assertEqual(counts(removed)["舊副本移除數量"], 3)
        self.assertEqual(self.store.total_sent(self.pair), 5)
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (5, 5, True))

    async def test_cleanup_requires_independent_confirmation_and_cancellation_keeps_old(self):
        op = await self.execute(PHOTO.id, ask=True)
        key, _, _ = await self.cleanup(op)
        with self.assertRaises(ValueError):
            await self.remove(key, confirmed=False)
        self.reclass.decline_cleanup(key)
        with self.assertRaises(ValueError):
            await self.remove(key)
        self.assertEqual(counts(self.reclass.journal.get(self.pair, op["id"]))["舊副本保留數量"], 1)
        self.assertFalse(self.api.remove_calls)

    async def test_missing_new_album_member_blocks_all_removals(self):
        op = await self.execute(3, PHOTO.id)
        primary = self.record(4)["dest"]
        del self.api.collections[TEST_TARGET.id][primary]
        key, payload, issues = await self.cleanup(op)
        self.assertTrue(issues)
        self.assertIsNone(key)
        self.assertEqual(payload, [])
        self.assertFalse(self.api.remove_calls)
        self.assertIn(self.old, self.api.collections[TEST_TARGET.id])

    async def test_invalid_new_content_keeps_old_primary_and_disables_cleanup(self):
        self.api.corrupt = True
        op = await self.execute(PHOTO.id)
        self.assertTrue(op["active"])
        self.assertEqual(counts(op)["失敗數量"], 1)
        self.assertEqual(self.record(PHOTO.id)["dest"], self.old)
        with self.assertRaises(ValueError):
            await self.cleanup(op)
        self.assertFalse(self.api.remove_calls)

    async def test_old_message_changed_after_confirmation_blocks_removal(self):
        op = await self.execute(PHOTO.id)
        key, _, _ = await self.cleanup(op)
        old = self.api.collections[TEST_TARGET.id][self.old]
        self.api.put(TEST_TARGET, replace(old, topic=999))
        with self.assertRaises(ValueError):
            await self.remove(key)
        self.assertFalse(self.api.remove_calls)

    async def test_changed_primary_id_before_removal_is_blocked(self):
        op = await self.execute(PHOTO.id)
        key, _, _ = await self.cleanup(op)
        with self.store.db:
            self.store.db.execute("UPDATE sends SET dest=? WHERE (account,source,target,id)=(?,?,?,?)",
                                  (999, *self.pair, PHOTO.id))
        with self.assertRaises(ValueError):
            await self.remove(key)
        self.assertFalse(self.api.remove_calls)

    async def test_cannot_reuse_confirmation_for_another_peer_or_another_attempt(self):
        op = await self.execute(PHOTO.id)
        key, _, _ = await self.cleanup(op)
        with self.assertRaises(ValueError):
            await self.reclass.remove(TEST_SOURCE, TEST_SOURCE, key, Control(), confirmed=True)
        await self.remove(key)
        with self.assertRaises(ValueError):
            await self.remove(key)

    async def test_forward_timeout_and_restart_reconciles_without_resend(self):
        self.api.problem = "timeout"
        op = await self.execute(PHOTO.id)
        calls = len(self.api.forwarded)
        self.assertEqual(self.record(PHOTO.id)["dest"], self.old)
        self.store.db.close()
        self.store = Store(self.path)
        self.setup_engine()
        recovered = await self.reclass.resume(TEST_SOURCE, TEST_TARGET, op["id"], Control())
        self.assertFalse(recovered["active"], recovered["data"])
        self.assertEqual(len(self.api.forwarded), calls)
        self.assertNotEqual(self.record(PHOTO.id)["dest"], self.old)

    async def test_timeout_without_evidence_never_retries_and_locks_overlapping_plan(self):
        self.api.problem = "undelivered"
        op = await self.execute(PHOTO.id)
        calls = len(self.api.forwarded)
        self.assertTrue((await self.reclass.resume(TEST_SOURCE, TEST_TARGET, op["id"], Control()))["active"])
        with self.assertRaises(ValueError):
            await self.prepare(PHOTO.id)
        self.assertEqual(len(self.api.forwarded), calls)

    async def test_floodwait_uses_the_same_random_id_and_normal_copy_does_not_duplicate(self):
        self.api.problem = "flood"
        op = await self.execute(PHOTO.id)
        self.assertFalse(op["active"], op["data"])
        self.assertGreater(self.store.wait_until(self.pair[0]), 0)
        calls = len(self.api.forwarded)
        repeated = await self.execute(PHOTO.id)
        self.assertEqual(counts(repeated)["重複略過數量"], 1)
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET, TEST,
                                  self.engine.confirmation(TEST_SOURCE, TEST_TARGET, TEST))
        self.assertEqual(len(self.api.forwarded), calls)

    async def test_interrupted_promotion_retries_verification_without_forwarding_again(self):
        from unittest.mock import patch

        from travel_migrator.reclassify import Journal
        promote = Journal.promote
        old = self.record(PHOTO.id)["dest"]
        with patch.object(Journal, "promote", side_effect=OSError("fixture interrupted before commit")):
            op = await self.execute(PHOTO.id)
        self.assertEqual(self.record(PHOTO.id)["dest"], old)
        self.assertTrue(op["active"])
        self.assertIsNotNone(op["data"]["batches"][0]["items"][0]["new"])
        calls = len(self.api.forwarded)
        self.store.db.close()
        self.store = Store(self.path)
        self.setup_engine()
        self.assertIs(Journal.promote, promote)
        resumed = await self.reclass.resume(TEST_SOURCE, TEST_TARGET, op["id"], Control())
        self.assertFalse(resumed["active"])
        self.assertEqual(len(self.api.forwarded), calls)

    async def test_deleted_after_request_timeout_can_only_be_reconciled_read_only(self):
        op = await self.execute(PHOTO.id)
        key, _, _ = await self.cleanup(op)
        self.api.remove_problem = "timeout"
        waiting = await self.remove(key)
        self.assertEqual(counts(waiting)["待確認移除數量"], 1)
        self.store.db.close()
        self.store = Store(self.path)
        self.setup_engine()
        key, payload, warnings = await self.cleanup(waiting)
        self.assertIsNone(key)
        self.assertEqual((payload, warnings), ([], []))
        self.assertEqual(counts(self.reclass.journal.get(self.pair, op["id"]))["舊副本移除數量"], 1)
        self.assertEqual(len(self.api.remove_calls), 1)

    async def test_topic_rename_invalidates_proposed_operation(self):
        key, _ = await self.prepare(PHOTO.id)
        del self.api.topics[(TEST_TARGET.id, "工具")]
        self.api.topics[(TEST_TARGET.id, "改名")] = 700
        orig = len(self.api.forwarded)
        with self.assertRaises(ValueError):
            await self.reclass.begin(TEST_SOURCE, TEST_TARGET, key, Control(), confirmed=True)
        self.assertEqual(len(self.api.forwarded), orig)

    async def test_readonly_audit_suggests_manually_forwarded_without_adopting_it(self):
        dest = self.api.collections[TEST_TARGET.id].pop(self.old)
        self.api.put(TEST_TARGET, replace(dest, id=999, topic=700))
        difference = await self.reclass.audit(TEST_SOURCE, TEST_TARGET, Control())
        row = next(row for row in difference["差異"] if row["來源 ID"] == PHOTO.id)
        self.assertEqual(row["未入帳候選（需人工核對）"], [{"目的地 ID": 999, "話題 ID": 700}])
        self.assertEqual(self.record(PHOTO.id)["dest"], self.old)
        self.assertFalse(self.api.remove_calls)

    async def test_pair_topic_preferences_and_dry_run_digest_are_isolated(self):
        scope = self.pair[:2]
        self.store.save_topic_options(scope, TEST_TARGET.id, "geo", 3)
        self.store.save_topic_options(scope, 123, "kind", 4)
        self.assertEqual(self.store.topic_options(scope, TEST_TARGET.id), ("geo", 3))
        self.assertEqual(self.store.topic_options(scope, 123), ("kind", 4))
        self.assertEqual(self.store.topic_options((scope[0], 124), TEST_TARGET.id), ("geo-kind", 1))
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        prepared = self.engine.dry_plans[self.pair]
        self.assertEqual(prepared, self.engine.plan_digest(TEST_SOURCE, TEST_TARGET, self.engine.rows(TEST_SOURCE, TEST_TARGET)))
        self.store.save_topic_options(scope, TEST_TARGET.id, "geo-kind", 2)
        with self.assertRaisesRegex(ValueError, "Dry Run"):
            await self.engine.migrate(TEST_SOURCE, TEST_TARGET, TEST,
                                      self.engine.confirmation(TEST_SOURCE, TEST_TARGET, TEST))


class UpgradeTests(unittest.TestCase):
    def test_existing_db_backed_up_before_schema_changes_without_losing_411_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "fixture.sqlite"
            with sqlite3.connect(path) as legacy:
                legacy.execute("CREATE TABLE sends (id INTEGER, status TEXT)")
                legacy.executemany("INSERT INTO sends VALUES (?, 'sent')", ((i,) for i in range(411)))
                legacy.execute("CREATE TABLE ocr_cache (account INTEGER,source INTEGER,cache_key TEXT,content TEXT)")
                legacy.execute("INSERT INTO ocr_cache VALUES (1,2,'cached','fixture')")
            legacy.close()
            store = Store(path)
            saved, = Path(folder).glob("fixture.pre-v1.1.1-*.sqlite")
            old_copy = sqlite3.connect(saved)
            self.assertEqual(old_copy.execute("SELECT count(*) FROM sends").fetchone()[0], 411)
            self.assertIsNone(old_copy.execute("SELECT name FROM sqlite_master WHERE name='reclass_operations'").fetchone())
            self.assertEqual(store.db.execute("SELECT count(*) FROM sends").fetchone()[0], 411)
            self.assertEqual(store.ocr((1, 2), "cached"), "fixture")
            old_copy.close()
            store.db.close()
