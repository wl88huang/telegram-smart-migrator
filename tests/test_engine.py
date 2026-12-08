import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from travel_migrator.classify import Classifier
from travel_migrator.engine import Cancelled, Control, Engine
from travel_migrator.model import LIVE, START, TEST, Flood, Message, Peer, Rejected
from travel_migrator.report import write_report
from travel_migrator.store import Store

DATE = "2024-03-01T00:00:00+00:00"
SOURCE = Peer(-1000000000041, "旅遊", broadcast=True)
TARGET = Peer(-1000000000042, "旅遊備份", forum=True)
TEST_SOURCE = Peer(-1000000000043, "測試來源", broadcast=True)
TEST_TARGET = Peer(-1000000000044, "測試目的地", forum=True)


class EmptyGazetteer:
    def get_cities(self):
        return {}

    def get_countries(self):
        return {}


class FakeTelegram:
    account = 501

    def __init__(self):
        self.collections = {p.id: {} for p in (SOURCE, TARGET, TEST_SOURCE, TEST_TARGET)}
        self.topics = {}
        self.next_id = 100
        self.forwarded = []
        self.writes = []
        self.problem = ""
        self.checked = []
        self.downloads = []
        self.peer_changes = {}
        self.flooded_ids = []
        self.history_fault = None
        self.archive = b"abc"

    def put(self, peer, *messages):
        self.collections[peer.id].update({m.id: m for m in messages})

    async def refresh(self, peer):
        return self.peer_changes.get(peer.id, peer)

    async def preflight(self, source, target):
        from travel_migrator.model import validate_pair
        validate_pair(await self.refresh(source), await self.refresh(target))

    async def latest(self, peer):
        return max(self.collections[peer.id], default=0)

    async def history(self, source, low, high, start):
        for mid, msg in sorted(self.collections[source.id].items(), reverse=True):
            if low < mid <= high and datetime.fromisoformat(msg.date) >= start:
                if mid == self.history_fault:
                    self.history_fault = None
                    raise Flood(0.001)
                yield replace(msg, evidence=dict(msg.evidence)), msg

    async def get(self, peer, ids):
        data = self.collections[peer.id]
        self.checked.append(peer.id)
        return {mid: data[mid] for mid in ids if mid in data}

    async def find_topic(self, target, name):
        return self.topics.get((target.id, name))

    async def check_topic(self, target, topic):
        if topic not in [tid for (pid, _), tid in self.topics.items() if pid == target.id]:
            raise ValueError("Topic closed")

    async def create_topic(self, source, target, name, random_id):
        self.next_id += 1
        self.writes.append(("topic", target.id))
        self.topics[(target.id, name)] = self.next_id
        if self.problem == "topic-timeout":
            self.problem = ""
            raise TimeoutError()
        return self.next_id

    async def forward(self, source, target, rows):
        self.writes.append(("forward", target.id))
        self.forwarded.append(tuple(row["id"] for row in rows))
        if self.problem == "rejected":
            self.problem = ""
            raise Rejected("CHAT_WRITE_FORBIDDEN")
        if self.problem == "flood":
            self.problem = ""
            self.flooded_ids.extend(row["random"] for row in rows)
            raise Flood(0.003)
        if self.flooded_ids:
            assert self.flooded_ids == [row["random"] for row in rows]
            self.flooded_ids.clear()
        if self.problem == "undelivered":
            self.problem = ""
            raise TimeoutError()
        batch = []
        for row in rows:
            original = self.collections[source.id][row["id"]]
            self.next_id += 1
            batch.append(replace(original, id=self.next_id, topic=row["topic"], album=9001 if original.album else None,
                                 origin=(source.id, original.id), date="2026-01-10T10:00:00+00:00"))
        self.put(target, *batch)
        if self.problem == "crash":
            self.problem = ""
            raise KeyboardInterrupt()
        if self.problem == "timeout":
            self.problem = ""
            raise TimeoutError()
        if self.problem == "missing-mapping":
            self.problem = ""
            return {}
        return {row["id"]: message.id for row, message in zip(rows, batch)}

    async def candidates(self, target, topic, baseline):
        return [m for m in self.collections[target.id].values() if m.id > baseline and m.topic == topic]

    async def media_bytes(self, peer, raw, msg):
        self.downloads.append(msg.id)

    async def backup_media(self, peer, raw, msg, destination, progress=None):
        self.downloads.append(msg.id)
        destination.write_bytes(self.archive)
        return destination


def fixture():
    return (
        Message(1, DATE, "韓國 釜山住宿"),
        Message(2, DATE, "信用卡", media={"kind": "document", "name": "C:/fake/path.pdf",
                                       "mime": "application/pdf", "size": 3, "id": 1000}),
        Message(3, DATE, "日本東京美食", media={"kind": "photo", "id": 1003}, album=18),
        Message(4, DATE, media={"kind": "photo", "id": 1004}, album=18),
    )


class EngineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.store = Store(self.folder / "test.sqlite")
        self.api = FakeTelegram()
        self.api.put(SOURCE, *fixture())
        self.api.put(TEST_SOURCE, *fixture())
        self.engine = Engine(self.api, self.store, Classifier(EmptyGazetteer()))

    async def asyncTearDown(self):
        self.store.db.close()
        self.temp.cleanup()

    async def simulate(self, source=TEST_SOURCE, target=TEST_TARGET, mode=TEST, retry=False):
        await self.engine.migrate(source, target)
        return await self.engine.migrate(
            source, target, mode, self.engine.confirmation(source, target, mode), retry=retry,
        )

    async def scan(self, source=TEST_SOURCE):
        return await self.engine.scan(source, Control())

    async def unlock(self):
        await self.scan()
        await self.simulate()
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (4, 4, True))

    async def test_dry_run_has_no_writes_and_source_stays_untouched(self):
        await self.scan()
        before = self.api.collections[TEST_SOURCE.id].copy()
        self.assertEqual((await self.engine.migrate(TEST_SOURCE, TEST_TARGET))["合計"], 4)
        self.assertEqual(self.api.writes, [])
        await self.simulate()
        self.assertEqual(before, self.api.collections[TEST_SOURCE.id])
        self.assertTrue(all(peer == TEST_TARGET.id for _, peer in self.api.writes))

    async def test_distinct_private_forum_and_broadcast_enforced(self):
        await self.scan()
        for bad in (TEST_SOURCE, replace(TEST_TARGET, public=True), replace(TEST_TARGET, forum=False)):
            with self.assertRaises(ValueError):
                await self.engine.migrate(TEST_SOURCE, bad)
        self.api.peer_changes[TEST_TARGET.id] = replace(TEST_TARGET, public=True)
        with self.assertRaises(ValueError):
            await self.simulate()
        self.assertEqual(self.api.writes, [])

    async def test_actual_test_then_live_and_only_with_exact_confirmation(self):
        await self.scan(SOURCE)
        await self.engine.migrate(SOURCE, TARGET)
        with self.assertRaisesRegex(ValueError, "實際複製"):
            await self.simulate(SOURCE, TARGET, LIVE)
        await self.unlock()
        with self.assertRaisesRegex(ValueError, "確認"):
            await self.engine.migrate(SOURCE, TARGET, LIVE, "yes")
        self.assertEqual(await self.simulate(SOURCE, TARGET, LIVE), 0)
        self.assertEqual(await self.engine.verify(SOURCE, TARGET, Control()), (4, 4, True))
        with self.assertRaisesRegex(ValueError, "獨立"):
            await self.simulate(TEST_SOURCE, TARGET, LIVE)
        with self.assertRaisesRegex(ValueError, "獨立"):
            await self.simulate(SOURCE, TEST_TARGET, LIVE)
        self.store.run_finished(self.engine.pair(TEST_SOURCE, TEST_TARGET), True, False)
        self.assertFalse(self.store.can_live(self.engine.pair(SOURCE, TARGET)))

    async def test_pending_plan_requires_dry_run_after_classification_change(self):
        await self.scan()
        await self.engine.migrate(TEST_SOURCE, TEST_TARGET)
        self.engine.assign(TEST_SOURCE, [4], "我的行程")
        selected = [c.topic for m, c, _ in self.engine.rows(TEST_SOURCE) if m.album]
        self.assertEqual(selected, ["我的行程", "我的行程"])
        confirmation = self.engine.confirmation(TEST_SOURCE, TEST_TARGET, TEST)
        with self.assertRaisesRegex(ValueError, "Dry Run"):
            await self.engine.migrate(TEST_SOURCE, TEST_TARGET, TEST, confirmation)
        self.assertFalse(self.api.writes)

    async def test_checkpoint_restart_reconciles_without_duplicate(self):
        await self.scan()
        self.api.problem = "crash"
        with self.assertRaises(KeyboardInterrupt):
            await self.simulate()
        self.assertEqual(self.api.forwarded, [(1,)])
        self.store.db.close()
        self.store = Store(self.folder / "test.sqlite")
        self.engine = Engine(self.api, self.store, Classifier(EmptyGazetteer()))
        await self.simulate()
        self.assertEqual(self.api.forwarded, [(1,), (2,), (3, 4)])
        self.assertEqual(await self.simulate(), 4)
        self.assertEqual(self.api.forwarded, [(1,), (2,), (3, 4)])

    async def test_timeout_without_evidence_is_never_resent(self):
        await self.scan()
        self.api.problem = "undelivered"
        with self.assertRaisesRegex(ValueError, "中斷"):
            await self.simulate()
        with self.assertRaisesRegex(ValueError, "待確認"):
            await self.simulate()
        await self.simulate(retry=True)
        self.assertEqual(self.api.forwarded, [(1,), (2,), (3, 4)])
        pair = self.engine.pair(TEST_SOURCE, TEST_TARGET)
        self.assertEqual(self.store.deliveries(pair, [1])[0]["status"], "uncertain")
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (3, 3, False))

    async def test_timeout_with_delivery_and_missing_response_ids(self):
        for problem in ["timeout", "missing-mapping"]:
            with self.subTest(problem=problem):
                peer = Peer(TEST_TARGET.id - (10 if problem == "timeout" else 20), problem, forum=True)
                self.api.collections[peer.id] = {}
                await self.scan()
                self.api.problem = problem
                if problem == "timeout":
                    with self.assertRaises(ValueError):
                        await self.simulate(target=peer)
                await self.simulate(target=peer)
                self.assertEqual(len(self.api.collections[peer.id]), 4)

    async def test_topic_timeout_reuses_unique_topic(self):
        await self.scan()
        self.api.problem = "topic-timeout"
        with self.assertRaises(TimeoutError):
            await self.simulate()
        names_before = dict(self.api.topics)
        await self.simulate()
        self.assertEqual(len(self.api.topics), 3)
        self.assertEqual({k: v for k, v in self.api.topics.items() if k in names_before}, names_before)

    async def test_flood_wait_persists_and_retries_with_same_random_ids(self):
        await self.scan()
        self.api.problem = "flood"
        await self.simulate()
        self.assertGreater(self.store.wait_until(self.api.account), 0)
        self.assertEqual(self.api.forwarded, [(1,), (1,), (2,), (3, 4)])

    async def test_definite_failure_is_reported_and_retryable(self):
        await self.scan()
        self.api.problem = "rejected"
        await self.simulate()
        pair = self.engine.pair(TEST_SOURCE, TEST_TARGET)
        self.assertEqual(self.store.deliveries(pair, [1])[0]["status"], "failed")
        await self.simulate()
        self.assertEqual(self.api.forwarded, [(1,), (2,), (3, 4)])
        await self.simulate(retry=True)
        self.assertEqual(self.api.forwarded, [(1,), (2,), (3, 4), (1,)])

    async def test_protected_and_service_messages_do_not_forward_or_download(self):
        attachment = {"kind": "document", "size": 3, "name": "sample.pdf"}
        self.api.put(TEST_SOURCE, Message(5, DATE, protected=True, media=attachment), Message(6, DATE, service=True))
        await self.engine.scan(TEST_SOURCE, Control(), media=True)
        await self.simulate()
        self.assertFalse(any(5 in ids or 6 in ids for ids in self.api.forwarded))
        manifest = await self.engine.archive_media(TEST_SOURCE, self.folder, Control())
        self.assertNotIn(5, self.api.downloads)
        self.assertEqual(next(x for x in manifest if x["來源 ID"] == 5)["狀態"], "受保護，未下載")

    async def test_attachment_integrity_uses_live_source_and_destination(self):
        await self.unlock()
        results = self.engine.rows(TEST_SOURCE, TEST_TARGET)
        document = next(row for msg, _, row in results if msg.id == 2)
        target = self.api.collections[TEST_TARGET.id][document["dest"]]
        self.api.put(TEST_TARGET, replace(target, media={**target.media, "size": 8, "name": "changed.pdf", "id": 7}))
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (4, 3, False))
        rows = self.engine.rows(TEST_SOURCE, TEST_TARGET)
        report = write_report(self.folder, rows, TEST_TARGET)
        self.assertEqual(report["附件完整性檢查"]["欄位不符"], 1)
        self.assertFalse(self.store.can_live(self.engine.pair(SOURCE, TARGET)))
        serialized = json.loads((self.folder / "verification.json").read_text(encoding="utf-8"))
        self.assertIn("size", serialized["訊息"][1]["問題"][0])
        self.assertIn(TEST_SOURCE.id, self.api.checked)

    async def test_album_is_atomic_and_mismatches_are_reported(self):
        await self.unlock()
        copies = self.api.collections[TEST_TARGET.id]
        album = next(message for message in copies.values() if message.album)
        self.api.put(TEST_TARGET, replace(album, album=None))
        checked, correct, passed = await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control())
        self.assertEqual((checked, correct, passed), (4, 2, False))

    async def test_members_added_after_snapshot_need_rescan(self):
        await self.scan()
        self.api.put(TEST_SOURCE, Message(5, DATE, album=18, media={"kind": "photo", "id": 1005}))
        await self.simulate()
        self.assertEqual(self.api.forwarded, [(1,), (2,)])
        await self.scan()
        await self.simulate(retry=True)
        self.assertEqual(self.api.forwarded[-1], (3, 4, 5))

    async def test_snapshot_survives_source_edits_and_records_original_category(self):
        await self.unlock()
        self.api.put(TEST_SOURCE, replace(fixture()[0], text="東京交通"))
        await self.scan()
        self.assertEqual(await self.engine.verify(TEST_SOURCE, TEST_TARGET, Control()), (4, 3, False))
        _, active, row = self.engine.rows(TEST_SOURCE, TEST_TARGET)[0]
        self.assertEqual(active.topic, "日本・東京｜交通")
        self.assertEqual(row["sent_category"], "韓國・釜山｜住宿")
        self.assertEqual(json.loads(row["snapshot"])["text"], "韓國 釜山住宿")

    async def test_incremental_scan_preserves_manual_category_and_existing_transfers(self):
        await self.unlock()
        self.engine.assign(TEST_SOURCE, [4], "自訂相簿")
        self.api.put(TEST_SOURCE, Message(5, DATE, "新加坡交通"))
        self.assertEqual(await self.scan(), 5)
        self.assertEqual(await self.simulate(), 4)
        self.assertEqual(self.api.forwarded[-1], (5,))
        self.assertEqual([label.topic for msg, label, _ in self.engine.rows(TEST_SOURCE) if msg.album],
                         ["自訂相簿", "自訂相簿"])

    async def test_scan_flood_cancel_and_pause(self):
        self.api.history_fault = 3
        self.assertEqual(await self.scan(), 4)
        ctl = Control()
        ctl.paused = True
        pending = asyncio.create_task(self.engine.scan(TEST_SOURCE, ctl))
        await asyncio.sleep(0.03)
        self.assertFalse(pending.done())
        ctl.paused = False
        self.assertEqual(await pending, 4)
        ctl = Control(lambda *_: setattr(ctl, "cancelled", True))
        with self.assertRaises(Cancelled):
            await self.engine.scan(TEST_SOURCE, ctl)
        self.assertFalse(self.store.scan_state(self.engine.scope(TEST_SOURCE))[1])
        self.assertEqual(await self.scan(), 4)

    async def test_start_boundary_is_taipei(self):
        assert START.tzinfo == UTC
        self.api.collections[TEST_SOURCE.id].clear()
        self.api.put(TEST_SOURCE, Message(1, "2024-02-29T15:59:59+00:00"),
                     Message(2, "2024-02-29T16:00:00+00:00"))
        self.assertEqual(await self.scan(), 1)
        self.assertEqual([m.id for m, _, _ in self.engine.rows(TEST_SOURCE)], [2])

    async def test_backup_uses_temporary_names_and_size_checks(self):
        await self.scan()
        manifest = await self.engine.archive_media(TEST_SOURCE, self.folder, Control())
        document = next(r for r in manifest if r["來源 ID"] == 2)
        self.assertEqual(document["檔案"], "media/2.pdf")
        self.assertEqual((self.folder / document["檔案"]).read_bytes(), b"abc")
        self.assertEqual(len(document["SHA-256"]), 64)
        self.api.archive = b"wrong"
        second = self.folder / "second"
        second.mkdir()
        failures = await self.engine.archive_media(TEST_SOURCE, second, Control())
        self.assertEqual(next(r for r in failures if r["來源 ID"] == 2)["狀態"], "附件大小不符")
        self.assertFalse(list((second / "media").glob("*.part")))
