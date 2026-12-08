"""Durable reclassification of copies already recorded in one private Topics group."""
import hashlib
import sqlite3
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

from .engine import Cancelled, groups
from .model import (
    LIVE,
    Flood,
    Message,
    Rejected,
    RemovalPermit,
    compare,
    fingerprint,
    token,
)
from .store import dump, unpack


def now():
    return datetime.now(UTC).isoformat()


def digest(value):
    return hashlib.sha256(dump(value).encode()).hexdigest()


class Journal:
    def __init__(self, store):
        self.db = store.db

    def history(self, pair):
        return [self.decode(r) for r in self.db.execute("""
            SELECT * FROM reclass_operations WHERE (account,source,target)=(?,?,?) ORDER BY created DESC
        """, pair)]

    @staticmethod
    def decode(row):
        return {**dict(row), "data": unpack(row["data"])}

    def get(self, pair, key):
        row = self.db.execute("""
            SELECT * FROM reclass_operations WHERE (account,source,target,id)=(?,?,?,?)
        """, (*pair, key)).fetchone()
        if not row:
            raise ValueError("找不到這組聊天的重新分類操作。")
        return self.decode(row)

    def start(self, pair, data):
        stamp = now()
        operation = uuid4().hex
        try:
            with self.db:
                self.db.execute("""
                    INSERT INTO reclass_operations (id,account,source,target,created,changed,active,data)
                    VALUES (?,?,?,?,?,?,?,?)
                """, (operation, *pair, stamp, stamp, int(bool(data["batches"])), dump(data)))
        except sqlite3.IntegrityError:
            raise ValueError("已有尚未完成的重新分類，請從歷史紀錄接續。") from None
        return self.get(pair, operation)

    def _update(self, op):
        active = any(batch["state"] not in {"done", "abandoned"} for batch in op["data"]["batches"])
        result = self.db.execute("""
            UPDATE reclass_operations SET data=?, changed=?, revision=revision+1, active=?
            WHERE id=? AND revision=?
        """, (dump(op["data"]), now(), active, op["id"], op["revision"]))
        if result.rowcount != 1:
            raise ValueError("操作紀錄已變動，請重新開啟後核對。")
        return int(active)

    def save(self, op):
        with self.db:
            active = self._update(op)
        op["revision"] += 1
        op["active"] = active

    def promote(self, op, batch, checks, new_messages):
        pair = op["account"], op["source"], op["target"]
        previous = deepcopy(batch)
        try:
            with self.db:
                for item, check, seen in zip(batch["items"], checks, new_messages, strict=True):
                    old, new = item["old"], item["new"]
                    collision = self.db.execute("""
                        SELECT 1 FROM sends WHERE account=? AND target=? AND dest=?
                    """, (pair[0], pair[2], new)).fetchone()
                    if collision:
                        raise ValueError("新副本 ID 已與其他主要副本配對。")
                    result = self.db.execute("""
                        UPDATE sends SET dest=?,topic=?,sent_category=?,result=?,random=?,note=?
                        WHERE (account,source,target,id,dest,topic)=(?,?,?,?,?,?) AND status='sent'
                    """, (new, op["data"]["topic"], op["data"]["name"], dump(check), item["random"],
                          f"已重新分類 · {op['id']}", *pair, item["id"], old, batch["old_topic"]))
                    if result.rowcount != 1:
                        raise ValueError("搬移主要紀錄已變更，舊副本將保留。")
                    item["verification"] = check
                    item["new_hash"] = fingerprint(seen)
                batch["state"] = "done"
                batch["verified_at"] = now()
                if op["data"]["ask_remove"]:
                    batch["cleanup"] = "pending"
                batch["error"] = ""
                active = self._update(op)
        except BaseException:
            batch.clear()
            batch.update(previous)
            raise
        op["revision"] += 1
        op["active"] = active


def counts(op):
    data = op["data"]
    batches = data["batches"]
    result = {"本次重新分類數量": sum(len(b["items"]) for b in batches),
              "成功重新分類數量": 0, "失敗數量": 0, "新副本驗證成功數量": 0,
              "舊副本保留數量": 0, "舊副本移除數量": 0, "待確認移除數量": 0,
              "重複略過數量": len(data["skipped"]), "尚未完成數量": 0}
    for batch in batches:
        length = len(batch["items"])
        done = batch["state"] == "done"
        result["成功重新分類數量"] += length if done else 0
        result["新副本驗證成功數量"] += length if done else 0
        result["失敗數量"] += length if batch["error"] and not done else 0
        result["尚未完成數量"] += 0 if done else length
        result["舊副本移除數量"] += length if batch["cleanup"] == "removed" else 0
        result["待確認移除數量"] += length if batch["cleanup"] in {"deleting", "pending"} else 0
        result["舊副本保留數量"] += length if batch["cleanup"] == "kept" else 0
    return result


def history_rows(op):
    data = op["data"]
    columns = {"queued": "未送出", "sending": "待核對新副本", "retry": "明確拒絕，可重試",
               "done": "主要副本已切換", "abandoned": "已放棄"}
    cleanup = {"kept": "保留", "pending": "待重新確認", "deleting": "待核對是否已移除", "removed": "已移除"}
    return [
        {"操作 ID": op["id"], "原始來源 ID": op["source"], "原始訊息 ID": item["id"],
         "grouped_id": batch["album"], "目的地群組 ID": op["target"],
         "原話題": batch["old_name"], "原話題 ID": batch["old_topic"], "原目的地訊息 ID": item["old"],
         "新話題": data["name"], "新話題 ID": data["topic"], "新目的地訊息 ID": item["new"],
         "時間": op["created"], "驗證時間": batch.get("verified_at"), "新副本驗證": item["verification"],
         "舊副本原搬移紀錄": item.get("old_record"), "狀態": columns[batch["state"]], "嘗試次數": batch["attempts"], "失敗原因": batch["error"],
         "舊副本": cleanup[batch["cleanup"]], "移除時間": batch.get("removed_at"),
         "移除說明": batch.get("cleanup_note"), "複製確認時間": data.get("copy_confirmed_at"),
         "移除確認": batch.get("cleanup_confirmations", [])}
        for batch in data["batches"] for item in batch["items"]
    ]


class Reclassifier:
    def __init__(self, engine):
        self.engine = engine
        self.store, self.api = engine.store, engine.api
        self.journal = Journal(self.store)
        # One-time tokens exist only in this process. A restart never authorizes deletion.
        self.copy_tokens = {}
        self.remove_tokens = {}
        self.current_permit = None

    def pair(self, source, target):
        pair = self.engine.pair(source, target)
        run = self.store.get_run(pair)
        if not run:
            raise ValueError("這組聊天沒有本工具的搬移紀錄。")
        self.store.mode_ok(pair, run["mode"])
        return pair

    async def write_gate(self, source, target, ctl, *, create=False, remove=False):
        pair = self.pair(source, target)
        run = self.store.get_run(pair)
        if run["mode"] == LIVE and not self.store.can_live(pair):
            raise ValueError("正式配對仍須保有已通過的獨立測試授權。")
        await self.engine.read(ctl, lambda: self.api.reclass_access(source, target, create=create, remove=remove))
        return pair

    def selection(self, pair, ids):
        wanted = set(ids)
        matched = []
        for batch in groups(self.store.items(pair[:2], pair)):
            contains = wanted.intersection(m.id for m, _, _ in batch)
            if contains:
                wanted.difference_update(contains)
                if any(row["status"] != "sent" or not row["dest"] or not row["topic"] for _, _, row in batch):
                    raise ValueError("包含尚未由本工具完整搬移的訊息或相簿。")
                matched.append(batch)
        if wanted or not matched:
            raise ValueError("請選擇這組聊天中已搬移的訊息。")
        return matched

    async def checked_topic(self, target, topic, name, ctl, *, accepting=True):
        topics = await self.engine.read(ctl, lambda: self.api.topic_info(target, [topic]))
        if topic not in topics or topics[topic][0] != name or (accepting and topics[topic][1]):
            raise ValueError("話題已關閉、改名或不存在，請重新整理後核對。")
        return topics[topic]

    async def check_album(self, peer, messages, ctl):
        if len(messages) == 1 and messages[0].album is None:
            return
        ids = [m.id for m in messages]
        if (not 2 <= len(ids) <= 10 or ids != sorted(set(ids)) or not messages[0].album
                or any(m.album != messages[0].album for m in messages)):
            raise ValueError("相簿群組、成員或順序不符。")
        found = await self.engine.read(ctl, lambda: self.api.album_members(peer, messages[0].album, ids, messages[0].topic))
        if set(found) != set(ids):
            raise ValueError("Telegram 相簿成員與本機紀錄不符，已保留原組。")

    async def get_items(self, peer, ids, ctl):
        return await self.engine.read(ctl, lambda: self.api.get(peer, ids))

    @staticmethod
    def require_items(found, ids):
        if set(found) != set(ids) or any(found[mid].id != mid or found[mid].service or found[mid].protected for mid in ids):
            raise ValueError("訊息已不存在、受限制、屬於系統服務或資料不符。")
        return [found[mid] for mid in ids]

    def require_primary(self, pair, batch, topic, field):
        ids = [item["id"] for item in batch["items"]]
        rows = self.store.deliveries(pair, ids)
        for item, row in zip(batch["items"], rows, strict=True):
            if row is None or row["status"] != "sent" or row["topic"] != topic or row["dest"] != item[field]:
                raise ValueError("本機的主要副本已變更，請重新核對。")
        return rows

    async def prepare(self, source, target, ids, topic, name, ctl):
        pair = await self.write_gate(source, target, ctl, create=topic is None)
        if any(row["active"] for row in self.journal.history(pair)):
            raise ValueError("已有尚未完成的重新分類，請從歷史紀錄接續。")
        if not name.strip() or len(name.encode("utf-16-le")) // 2 > 128 or any(ord(ch) < 32 for ch in name):
            raise ValueError("請提供合法的話題名稱。")
        if topic is not None:
            await self.checked_topic(target, topic, name, ctl)
        elif await self.engine.read(ctl, lambda: self.api.find_topic(target, name)) is not None:
            raise ValueError("已存在同名話題，請重新整理後選擇既有話題。")
        batches, skipped = [], []
        topic_names = {}
        selection = self.selection(pair, ids)
        await self.engine.read(ctl, lambda: self.api.reclass_access(
            source, target, messages=[m for group in selection for m, _, row in group if row["topic"] != topic],
        ))
        for group in selection:
            sources, _, recorded = zip(*group, strict=True)
            old_topics = {row["topic"] for row in recorded}
            if len(old_topics) != 1:
                raise ValueError("來源相簿已分散至不同話題，無法安全整組重新分類。")
            old_topic = next(iter(old_topics))
            message_ids = [m.id for m in sources]
            if topic == old_topic:
                skipped.extend(message_ids)
                continue
            old_ids = [row["dest"] for row in recorded]
            originals = self.require_items(await self.get_items(source, message_ids, ctl), message_ids)
            old_copies = self.require_items(await self.get_items(target, old_ids, ctl), old_ids)
            await self.check_album(source, originals, ctl)
            await self.check_album(target, old_copies, ctl)
            if old_topic not in topic_names:
                info = await self.engine.read(ctl, lambda mid=old_topic: self.api.topic_info(target, [mid]))
                if old_topic not in info:
                    raise ValueError("舊話題已不存在。")
                topic_names[old_topic] = info[old_topic][0]
            rows = []
            for original, old, row in zip(originals, old_copies, recorded, strict=True):
                stored = Message(**unpack(row["snapshot"])) if row["snapshot"] else None
                if (not stored or fingerprint(stored) != fingerprint(original)
                        or compare(original, old, old_topic)["問題"]):
                    raise ValueError(f"來源 {original.id} 與舊副本或原搬移快照不符。請先執行唯讀核對。")
                rows.append({"id": original.id, "old": old.id, "new": None, "old_hash": fingerprint(old),
                             "source_hash": fingerprint(original), "random": token(), "verification": None,
                             "old_record": {key: row[key] for key in ("random", "sent_category", "result", "note")}})
            batches.append({"album": originals[0].album, "old_topic": old_topic, "old_name": topic_names[old_topic],
                            "state": "queued", "cleanup": "kept", "error": "", "items": rows, "attempts": 0})
        data = {"topic": topic, "name": name, "topic_started": False, "batches": batches, "skipped": skipped}
        key = digest((pair, data))
        self.copy_tokens.clear()
        self.copy_tokens[key] = (pair, dump(data))
        return key, data

    async def begin(self, source, target, key, ctl, *, confirmed=False, ask_remove=False):
        if confirmed is not True:
            raise ValueError("請明確確認重新分類。")
        pair = self.pair(source, target)
        receipt = self.copy_tokens.pop(key, None)
        if not receipt or receipt[0] != pair:
            raise ValueError("請先針對選取的訊息執行 Dry Run 並確認。")
        data = unpack(receipt[1])
        if key != digest((pair, data)):
            raise ValueError("重新分類計畫已改變。")
        await self.write_gate(source, target, ctl, create=data["topic"] is None)
        data.update({"copy_confirmed_at": now(), "copy_confirmation": key, "ask_remove": bool(ask_remove)})
        op = self.journal.start(pair, data)
        return await self.resume(source, target, op["id"], ctl)

    async def confirmed_topic(self, source, target, pair, op, ctl):
        data = op["data"]
        if data["topic"] is None:
            if not data["topic_started"]:
                if await self.engine.read(ctl, lambda: self.api.find_topic(target, data["name"])) is not None:
                    raise ValueError("同名話題在確認後已出現，請核對並重新建立計畫。")
                data["topic_started"] = True
                self.journal.save(op)
            data["topic"] = await self.engine.topic(source, target, pair, data["name"], ctl)
            self.journal.save(op)
        await self.checked_topic(target, data["topic"], data["name"], ctl)

    async def resume(self, source, target, op_id, ctl):
        pair = await self.write_gate(source, target, ctl)
        op = self.journal.get(pair, op_id)
        if not op["active"]:
            return op
        await self.confirmed_topic(source, target, pair, op, ctl)
        batches = op["data"]["batches"]
        for index, batch in enumerate(batches, 1):
            await ctl.checkpoint()
            if batch["state"] not in {"done", "abandoned"}:
                try:
                    await self.move_batch(source, target, pair, op, batch, ctl)
                except Cancelled:
                    raise
                except (OSError, TimeoutError, ValueError, Rejected) as exc:
                    batch["error"] = str(exc) if isinstance(exc, (ValueError, Rejected)) else type(exc).__name__
                    self.journal.save(op)
                except Exception as exc:
                    batch["error"] = type(exc).__name__
                    self.journal.save(op)
            ctl.update(int(100 * index / len(batches)), f"已處理 {index}/{len(batches)} 組重新分類")
        return op

    async def move_batch(self, source, target, pair, op, batch, ctl):
        data, items = op["data"], batch["items"]
        self.require_primary(pair, batch, batch["old_topic"], "old")
        await self.checked_topic(target, batch["old_topic"], batch["old_name"], ctl, accepting=False)
        await self.checked_topic(target, data["topic"], data["name"], ctl)
        source_ids, old_ids = [i["id"] for i in items], [i["old"] for i in items]
        originals = self.require_items(await self.get_items(source, source_ids, ctl), source_ids)
        old = self.require_items(await self.get_items(target, old_ids, ctl), old_ids)
        if any(fingerprint(m) != i["source_hash"] or fingerprint(o) != i["old_hash"]
               for m, o, i in zip(originals, old, items, strict=True)):
            raise ValueError("來源或原有副本在 Dry Run 後變更，停止轉傳。")
        await self.check_album(source, originals, ctl)
        await self.check_album(target, old, ctl)
        if batch["state"] in {"queued", "retry"}:
            await self.engine.read(ctl, lambda: self.api.reclass_access(source, target, messages=originals))
            while True:
                await ctl.checkpoint()
                batch["baseline"] = await self.engine.read(ctl, lambda: self.api.latest(target))
                batch["state"] = "sending"
                batch["attempts"] += 1
                self.journal.save(op)
                try:
                    mapped = await self.api.forward(source, target, [
                        {"id": i["id"], "random": i["random"], "topic": data["topic"]} for i in items
                    ])
                except Flood as exc:
                    self.store.flood(pair[0], exc.seconds)
                    batch["state"] = "retry"
                    self.journal.save(op)
                    await ctl.cooldown(self.store, pair[0])
                    continue
                except Rejected:
                    batch["state"] = "retry"
                    self.journal.save(op)
                    raise
                for item in items:
                    mid = mapped.get(item["id"])
                    if isinstance(mid, int) and mid > batch["baseline"] and mid not in old_ids:
                        item["new"] = mid
                if len({i["new"] for i in items if i["new"]}) != sum(bool(i["new"]) for i in items):
                    for item in items:
                        item["new"] = None
                self.journal.save(op)
                break
        if any(i["new"] is None for i in items):
            candidates = await self.engine.read(ctl, lambda: self.api.candidates(target, data["topic"], batch["baseline"]))
            occupied = set(old_ids) | {i["new"] for i in items}
            for original, item in zip(originals, items, strict=True):
                if item["new"] is not None:
                    continue
                matches = [m.id for m in candidates if m.id not in occupied and m.id > batch["baseline"]
                           and tuple(m.origin or ()) == (source.id, original.id)
                           and not compare(original, m, data["topic"])["問題"]]
                if len(matches) == 1:
                    item["new"] = matches[0]
                    occupied.add(matches[0])
            self.journal.save(op)
        if any(i["new"] is None for i in items):
            raise ValueError("送出結果不明。只會繼續核對目的地，舊副本保留。")
        new_ids = [i["new"] for i in items]
        new = self.require_items(await self.get_items(target, new_ids, ctl), new_ids)
        checks = [{**compare(m, c, data["topic"]), "目的地實際話題": data["name"]}
                  for m, c in zip(originals, new, strict=True)]
        for item, check in zip(items, checks, strict=True):
            item["verification"] = check
        if any(check["問題"] for check in checks):
            raise ValueError("新副本完整性不符，主要紀錄和舊副本保持原樣。")
        await self.check_album(target, new, ctl)
        await self.checked_topic(target, data["topic"], data["name"], ctl)
        self.journal.promote(op, batch, checks, new)

    async def inspect_cleanup(self, source, target, pair, op, batch, ctl):
        data, items = op["data"], batch["items"]
        self.require_primary(pair, batch, data["topic"], "new")
        await self.checked_topic(target, batch["old_topic"], batch["old_name"], ctl, accepting=False)
        await self.checked_topic(target, data["topic"], data["name"], ctl)
        old_ids, new_ids = [i["old"] for i in items], [i["new"] for i in items]
        current_new = self.require_items(await self.get_items(target, new_ids, ctl), new_ids)
        if any(not i["verification"] or i["verification"]["問題"] or c.topic != data["topic"]
               or fingerprint(c) != i["new_hash"] for i, c in zip(items, current_new, strict=True)):
            raise ValueError("新副本的話題或內容已變更，禁止移除。")
        # Read the original again so a recently altered source invalidates old authorizations.
        mids = [i["id"] for i in items]
        originals = self.require_items(await self.get_items(source, mids, ctl), mids)
        if any(fingerprint(m) != i["source_hash"] or compare(m, c, data["topic"])["問題"]
               for i, m, c in zip(items, originals, current_new, strict=True)):
            raise ValueError("來源與新副本的核對未通過，禁止移除。")
        await self.check_album(target, current_new, ctl)
        old = await self.get_items(target, old_ids, ctl)
        if not old and batch["cleanup"] == "deleting":
            batch["cleanup"] = "removed"
            batch["removed_at"] = now()
            batch["cleanup_note"] = "先前已記錄經確認的移除意圖，現已核對所有舊副本不存在"
            self.journal.save(op)
            return False
        if set(old) != set(old_ids):
            raise ValueError("部分或全部舊副本已由外部變更，禁止移除剩餘訊息。")
        old = self.require_items(old, old_ids)
        if any(c.topic != batch["old_topic"] or fingerprint(c) != item["old_hash"]
               for item, c in zip(items, old, strict=True)):
            raise ValueError("舊副本 ID、內容或話題已變更，禁止移除。")
        await self.check_album(target, old, ctl)
        return True

    async def prepare_cleanup(self, source, target, op_id, ctl):
        pair = await self.write_gate(source, target, ctl, remove=True)
        op = self.journal.get(pair, op_id)
        if any(batch["state"] != "done" for batch in op["data"]["batches"]):
            raise ValueError("本次重新分類仍有未完成或失敗的組別，舊副本全部保留。")
        batches, problems = [], []
        for index, batch in enumerate(op["data"]["batches"]):
            if batch["state"] != "done" or batch["cleanup"] == "removed":
                continue
            try:
                if await self.inspect_cleanup(source, target, pair, op, batch, ctl):
                    batches.append(index)
            except ValueError as exc:
                problems.append(f"{batch['items'][0]['id']} · {exc}")
        self.remove_tokens.clear()
        if not batches or problems:
            return None, [], problems
        payload = self.cleanup_payload(op, batches)
        key = digest((pair, op["id"], payload, uuid4().hex))
        self.remove_tokens[key] = (pair, op["id"], op["revision"], batches, payload)
        return key, payload, problems

    @staticmethod
    def cleanup_payload(op, indices):
        data = op["data"]
        return [{"舊話題": batch["old_name"], "舊話題 ID": batch["old_topic"],
                 "新話題": data["name"], "新話題 ID": data["topic"],
                 "舊副本": [i["old"] for i in batch["items"]], "新副本": [i["new"] for i in batch["items"]]}
                for batch in (data["batches"][i] for i in indices)]

    async def remove(self, source, target, key, ctl, *, confirmed=False):
        if confirmed is not True:
            raise ValueError("必須獨立確認本次指定的舊副本。")
        pair = self.pair(source, target)
        receipt = self.remove_tokens.pop(key, None)
        if not receipt or receipt[0] != pair:
            raise ValueError("必須獨立確認本次指定的舊副本。")
        _, ident, revision, indices, payload = receipt
        op = self.journal.get(pair, ident)
        if (op["revision"] != revision or payload != self.cleanup_payload(op, indices)
                or any(batch["state"] != "done" for batch in op["data"]["batches"])):
            raise ValueError("確認後紀錄已變更，請重新核對。")
        await self.write_gate(source, target, ctl, remove=True)
        data = op["data"]
        # Check every proposed unit before the first delete. Each unit is checked again at send time.
        if not all([await self.inspect_cleanup(source, target, pair, op, data["batches"][index], ctl)
                    for index in indices]):
            raise ValueError("本次移除清單已變更，請重新核對並確認。")
        for index in indices:
            batch = data["batches"][index]
            await ctl.checkpoint()
            if not await self.inspect_cleanup(source, target, pair, op, batch, ctl):
                continue
            self.require_primary(pair, batch, data["topic"], "new")
            entries = tuple((i["old"], i["old_hash"], i["new"], i["new_hash"]) for i in batch["items"])
            permit = RemovalPermit(ident, pair, batch["old_topic"], data["topic"],
                                   batch["old_name"], data["name"], entries, key)
            batch.setdefault("cleanup_confirmations", []).append({"time": now(), "key": key, "entries": entries})
            batch["cleanup"] = "deleting"
            self.journal.save(op)
            self.current_permit = permit
            try:
                await self.api._remove_verified_old(source, target, permit, self.removal_authorized)
            except Flood as exc:
                self.store.flood(pair[0], exc.seconds)
                batch["cleanup"] = "pending"
                batch["cleanup_note"] = f"Telegram 限流 {exc.seconds} 秒，移除需再次確認"
                self.journal.save(op)
                return op
            except (ValueError, Rejected) as exc:
                batch["cleanup"] = "kept"
                batch["cleanup_note"] = str(exc)
                self.journal.save(op)
                return op
            except Exception as exc:
                batch["cleanup_note"] = f"移除結果待查證（{type(exc).__name__}）"
                self.journal.save(op)
                return op
            finally:
                self.current_permit = None
            still = await self.get_items(target, [i["old"] for i in batch["items"]], ctl)
            if still:
                batch["cleanup_note"] = "仍可讀到部分或全部舊副本，停止後續移除"
                self.journal.save(op)
                return op
            batch["cleanup"] = "removed"
            batch["removed_at"] = now()
            batch["cleanup_note"] = "移除後已核對舊副本不存在"
            self.journal.save(op)
        return op

    def decline_cleanup(self, key):
        receipt = self.remove_tokens.pop(key, None)
        if not receipt:
            return
        pair, ident, revision, indices, _ = receipt
        op = self.journal.get(pair, ident)
        if op["revision"] != revision:
            return
        for index in indices:
            batch = op["data"]["batches"][index]
            if batch["cleanup"] == "pending":
                batch["cleanup"] = "kept"
                batch["cleanup_note"] = "使用者保留舊副本"
        self.journal.save(op)

    def removal_authorized(self, permit):
        if self.current_permit != permit:
            return False
        op = self.journal.get(permit.pair, permit.operation)
        data = op["data"]
        if (data["topic"], data["name"]) != (permit.new_topic, permit.new_name):
            return False
        for batch in data["batches"]:
            if (batch["state"] != "done" or batch["cleanup"] != "deleting"
                    or (batch["old_topic"], batch["old_name"]) != (permit.old_topic, permit.old_name)):
                continue
            entries = tuple((i["old"], i["old_hash"], i["new"], i["new_hash"]) for i in batch["items"])
            if entries != permit.entries or any(i["verification"]["問題"] for i in batch["items"]):
                continue
            if batch["cleanup_confirmations"][-1]["key"] != permit.confirmation:
                continue
            self.require_primary(permit.pair, batch, permit.new_topic, "new")
            return True
        return False

    def abandon_unsent(self, source, target, op_id):
        pair = self.pair(source, target)
        op = self.journal.get(pair, op_id)
        for batch in op["data"]["batches"]:
            if batch["state"] in {"queued", "retry"}:
                batch["state"] = "abandoned"
                batch["error"] = "使用者放棄未送出的批次"
        self.journal.save(op)
        return op

    async def verify_current(self, source, target, op_id, ctl):
        pair = self.pair(source, target)
        await self.engine.read(ctl, lambda: self.api.preflight(source, target))
        op = self.journal.get(pair, op_id)
        data = op["data"]
        summary = []
        for batch in data["batches"]:
            if batch["state"] != "done":
                continue
            await ctl.checkpoint()
            items = batch["items"]
            ids = [i["id"] for i in items]
            dest_ids = [i["new"] for i in items]
            active = self.store.deliveries(pair, ids)
            if any(row is None or row["dest"] != item["new"] or row["topic"] != data["topic"]
                   for row, item in zip(active, items, strict=True)):
                summary.extend({"來源 ID": i["id"], "目的地 ID": i["new"],
                                "問題": ["這筆是歷史副本，主要對應已變更"]} for i in items)
                continue
            originals = await self.get_items(source, ids, ctl)
            copies = await self.get_items(target, dest_ids, ctl)
            batch_issue = None
            try:
                await self.checked_topic(target, data["topic"], data["name"], ctl, accepting=False)
                await self.check_album(target, self.require_items(copies, dest_ids), ctl)
            except ValueError as exc:
                batch_issue = str(exc)
            for item in items:
                mid, dest = item["id"], item["new"]
                original, target_msg = originals.get(mid), copies.get(dest)
                check = compare(original, target_msg, data["topic"])
                if batch_issue:
                    check["問題"].append(batch_issue)
                if original and fingerprint(original) != item["source_hash"]:
                    check["問題"].append("來源與重新分類時不符")
                if target_msg and fingerprint(target_msg) != item["new_hash"]:
                    check["問題"].append("新副本與完成驗證時不符")
                summary.append({"來源 ID": mid, "目的地 ID": dest, "問題": check["問題"]})
        return summary

    async def audit(self, source, target, ctl):
        pair = self.pair(source, target)
        await self.engine.read(ctl, lambda: self.api.preflight(source, target))
        rows = [(m, r) for m, _, r in self.store.items(pair[:2], pair) if r["status"] == "sent"]
        messages = await self.get_items(target, [r["dest"] for _, r in rows], ctl)
        originals = await self.get_items(source, [m.id for m, _ in rows], ctl)
        expected = {r["dest"] for _, r in rows}
        older = {}
        for op in self.journal.history(pair):
            for batch in op["data"]["batches"]:
                if batch["state"] == "done" and batch["cleanup"] == "kept":
                    older.update({i["old"]: (i["id"], batch["old_topic"], i["old_hash"]) for i in batch["items"]})
            expected.update(i["old"] for b in op["data"]["batches"] for i in b["items"])
            expected.update(i["new"] for b in op["data"]["batches"] for i in b["items"] if i["new"])
        possible = {}
        # Read topic history candidates; no matching is committed during audit.
        for message in await self.engine.read(ctl, lambda: self.api.forwarded_copies(source, target)):
            origin = tuple(message.origin or ())
            if len(origin) == 2 and origin[0] == source.id and message.id not in expected:
                possible.setdefault(origin[1], []).append(message)
        differences = []
        topics = {}
        unique = sorted({m.topic for m in messages.values() if m.topic})
        for start in range(0, len(unique), 100):
            info = await self.engine.read(ctl, lambda keys=unique[start:start + 100]: self.api.topic_info(target, keys))
            topics.update(info)
        for item, row in rows:
            original = originals.get(item.id)
            current = messages.get(row["dest"])
            issues = compare(original, current, row["topic"])["問題"]
            if current and current.topic in topics and row["sent_category"] and topics[current.topic][0] != row["sent_category"]:
                issues.append(f"話題目前名稱：{topics[current.topic][0]}")
            suggestions = [
                {"目的地 ID": m.id, "話題 ID": m.topic} for m in possible.get(item.id, [])
                if original and m.topic and not compare(original, m, m.topic)["問題"]
            ]
            if issues or suggestions:
                differences.append({"來源 ID": item.id, "紀錄目的地 ID": row["dest"], "紀錄話題 ID": row["topic"],
                                    "差異": issues, "未入帳候選（需人工核對）": suggestions})
        historical = await self.get_items(target, list(older), ctl)
        for mid, (source_id, topic, saved) in older.items():
            actual = historical.get(mid)
            if not actual or fingerprint(actual) != saved:
                differences.append({"來源 ID": source_id, "紀錄目的地 ID": mid, "紀錄話題 ID": topic,
                                    "差異": ["歷史副本已不存在或已變更"], "未入帳候選（需人工核對）": []})
        return {"已核對主要副本": len(rows), "已核對歷史副本": len(older), "差異數": len(differences), "差異": differences}
