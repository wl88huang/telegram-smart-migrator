import asyncio
import hashlib
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .classify import SHORT_HOSTS, map_evidence
from .extract import MAX_ANALYSIS_BYTES, attachment_evidence, expand_short
from .model import (
    DRY,
    LIVE,
    PENDING,
    START,
    TEST,
    Flood,
    Message,
    Rejected,
    compare,
    validate_pair,
)
from .store import dump, unpack


class Cancelled(Exception):
    pass


class Control:
    def __init__(self, update=lambda *_: None):
        self.update = update
        self.paused = False
        self.cancelled = False

    async def checkpoint(self):
        while self.paused and not self.cancelled:
            await asyncio.sleep(0.15)
        if self.cancelled:
            raise Cancelled()

    async def cooldown(self, store, account):
        while (remaining := store.wait_until(account) - time.time()) > 0:
            await self.checkpoint()
            self.update(None, f"Telegram 要求等待 {int(remaining) + 1} 秒")
            await asyncio.sleep(min(1, remaining))


def groups(items):
    batches = {}
    for item in items:
        message = item[0]
        key = ("album", message.album) if message.album else ("message", message.id)
        batches.setdefault(key, []).append(item)
    return list(batches.values())


def planned(items):
    result, parent_topics = [], {}
    for group in groups(items):
        chosen = next((label for _, label, row in group if row["manual"]), group[0][1])
        # A reply with weak evidence can follow its scanned parent into the same topic.
        if chosen.topic == PENDING and not any("矛盾" in reason for reason in chosen.reasons) and not any(row["manual"] for _, _, row in group):
            parents = {parent_topics[m.reply].topic: parent_topics[m.reply]
                       for m, _, _ in group if m.reply in parent_topics and parent_topics[m.reply].topic != PENDING}
            if len(parents) == 1:
                parent = next(iter(parents.values()))
                chosen = replace(parent, score=0.7, reasons=("沿用來源回覆對象的分類",))
        for message, _, row in group:
            parent_topics[message.id] = chosen
            result.append((message, chosen, row))
    return sorted(result, key=lambda item: item[0].id)


class Engine:
    def __init__(self, api, store, classifier):
        self.api, self.store, self.classifier = api, store, classifier
        self.dry_plans = {}
        self.semantic = None
        self.semantic_error = ""

    def scope(self, source):
        return self.api.account, source.id

    def pair(self, source, target):
        validate_pair(source, target)
        return (*self.scope(source), target.id)

    async def read(self, ctl, action):
        while True:
            await ctl.checkpoint()
            await ctl.cooldown(self.store, self.api.account)
            try:
                return await action()
            except Flood as exc:
                self.store.flood(self.api.account, exc.seconds)

    def rows(self, source, target=None):
        pair = self.pair(source, target) if target else None
        start, end = self.store.current_range(self.scope(source))
        rows = self.store.items(self.scope(source), pair)
        return self.apply_plan(source, planned([
            row for row in rows if (not start or row[0].date >= start) and (not end or row[0].date < end)
        ]), target)

    def apply_plan(self, source, rows, target=None):
        scope = self.scope(source)
        mode, minimum = self.store.topic_options(scope, target.id if target else None)
        rules = self.store.rules(scope)
        adjusted = []
        for msg, label, row in rows:
            country, city, region, kind = label.country, label.city, label.region, label.kind
            locality = city or region
            geo = "・".join(filter(None, (country, locality)))
            topics = {"country": country or kind, "city": locality or country or kind,
                      "kind": kind or geo, "geo": geo or kind, "geo-kind": label.topic,
                      "custom": label.topic if label.topic in rules or kind in rules else PENDING}
            name = label.topic
            if name != PENDING and not row["manual"] and name not in rules and not row["sent_category"]:
                name = topics.get(mode, label.topic) or PENDING
            visited = set()
            while not row["manual"] and name not in visited and name in rules and rules[name][1]:
                visited.add(name)
                name = rules[name][1]
            adjusted.append((msg, replace(label, topic=name), row))
        for batch in groups(adjusted):
            if not batch[0][0].album:
                continue
            staged = next((item for item in batch if item[2]["sent_category"] or item[2]["manual"]), batch[0])
            ids = {m.id for m, _, _ in batch}
            adjusted = [(m, staged[1] if m.id in ids else label, row) for m, label, row in adjusted]
        counts = Counter(row["sent_category"] or label.topic for _, label, row in adjusted)
        return [(msg, replace(label, topic=PENDING, reasons=(*label.reasons, "未達獨立話題最少訊息數")),
                 row) if counts[label.topic] < minimum and not row["manual"] and not row["sent_category"]
                and label.topic != PENDING else (msg, label, row) for msg, label, row in adjusted]

    def classify_group(self, messages, rules):
        result = self.classifier.classify(messages, rules)
        if self.semantic and not self.semantic_error:
            try:
                return self.semantic.suggest(result, messages)
            except Exception as exc:
                self.semantic_error = type(exc).__name__
        return result

    async def scan(self, source, ctl, *, full=False, media=False, short=False, ocr=None,
                   start=START, end=None, incremental=None, recognize=False):
        source = await self.read(ctl, lambda: self.api.refresh(source))
        if not source.broadcast or source.public:
            raise ValueError("請選擇私人廣播頻道。")
        scope = self.scope(source)
        previous, _ = self.store.scan_state(scope)
        earliest = start or datetime(1970, 1, 1, tzinfo=UTC)
        if end and start and end <= start:
            raise ValueError("結束日期必須晚於開始日期。")
        span = dump([start.isoformat() if start else None, end.isoformat() if end else None])
        range_state = self.store.range_state(scope, span) if incremental is not None else None
        if range_state and range_state["cursor"] is not None:
            upper = range_state["upper_bound"]
            low = range_state["lower_bound"]
            last = range_state["cursor"] + 1
        else:
            low = (0 if full else max(0, previous - 32)) if incremental is None else (
                range_state["high"] if incremental and range_state else 0)
            upper = await self.read(ctl, lambda: self.api.latest(source))
            last = upper + 1
            if incremental is not None:
                self.store.start_range(scope, span, low, upper)
        self.store.scan_ready(scope, previous, False)
        rules = self.store.rules(scope)
        bucket, pending = [], []
        count = fresh = cached = recognized = 0
        touched_albums = set()
        saved_cursor = last - 1

        async def collect():
            nonlocal saved_cursor
            if bucket:
                label = await asyncio.to_thread(self.classify_group, bucket, rules)
                pending.extend((message, label) for message in bucket)
                saved_cursor = bucket[-1].id - 1
                bucket.clear()
            if len(pending) >= 25:
                checkpoint = (span, saved_cursor) if incremental is not None else None
                self.store.ingest(scope, pending, checkpoint)
                pending.clear()

        while last > low + 1:
            iterator = self.api.history(source, low, last - 1, earliest)
            try:
                while True:
                    await ctl.checkpoint()
                    try:
                        msg, raw = await anext(iterator)
                    except StopAsyncIteration:
                        last = low + 1
                        break
                    last = msg.id
                    if end and datetime.fromisoformat(msg.date) >= end:
                        continue
                    prior = self.store.message(scope, msg.id)
                    fresh += prior is None
                    hit = self.restore_evidence(scope, msg, media, short, ocr, prior)
                    if (ocr and msg.media.get("id") and not msg.protected and
                            (msg.media.get("kind") == "photo" or msg.media.get("mime", "").startswith("image/"))):
                        key = self.ocr_key(ocr, msg)
                        cached_text = None if recognize else self.store.ocr(scope, key)
                        if cached_text is not None:
                            msg.evidence["OCR"] = cached_text
                            msg.evidence["OCR版本"] = key
                            msg.evidence["OCR裝置"] = "快取"
                            hit = True
                        elif not recognize and ("OCR" in msg.evidence and msg.evidence.get("OCR版本") in {None, key}):
                            hit = True
                        else:
                            msg.evidence.pop("OCR", None)
                            msg.evidence.pop("OCR版本", None)
                    cached += hit
                    had_ocr = "OCR" in msg.evidence
                    await self.enrich(source, msg, raw, ctl, media, short, ocr, recognize=recognize)
                    recognized += not had_ocr and "OCR" in msg.evidence
                    if msg.album:
                        touched_albums.add(msg.album)
                    if not msg.album or (bucket and msg.album != bucket[-1].album):
                        await collect()
                    bucket.append(msg)
                    count += 1
                    ctl.update(min(99, int((upper - last + 1) * 100 / max(1, upper - low))),
                               f"掃描中，本次讀取 {count} 則，新增 {fresh} 則，快取 {cached} 則")
            except Flood as exc:
                self.store.flood(self.api.account, exc.seconds)
                await ctl.cooldown(self.store, self.api.account)
            finally:
                await iterator.aclose()
        await collect()
        self.store.ingest(scope, pending)
        if touched_albums or (range_state and range_state["cursor"] is not None):
            for group in groups(self.store.items(scope)):
                if not group[0][0].album or any(row["manual"] for _, _, row in group):
                    continue
                if group[0][0].album in touched_albums or range_state and range_state["cursor"] is not None:
                    messages = [msg for msg, _, _ in group]
                    label = await asyncio.to_thread(self.classify_group, messages, rules)
                    self.store.ingest(scope, [(msg, label) for msg in messages])
        if incremental is not None:
            now = datetime.now(UTC).isoformat()
            self.store.finish_range(scope, span, upper, now)
        self.store.scan_ready(scope, max(previous, upper), True)
        total = self.store.count(scope)
        ctl.update(100, f"本次讀取 {count} 則／新增 {fresh} 則／歷史累計 {total} 則／快取 {cached} 則／OCR 重新辨識 {recognized} 則"
                   + (f"｜本機語意模型未完成（{self.semantic_error}），已沿用規則" if self.semantic_error else ""))
        return count

    @staticmethod
    def ocr_key(ocr, msg):
        return f"{ocr.cache_version}:{msg.media['kind']}:{msg.media['id']}"

    def restore_evidence(self, scope, msg, media, short, ocr, previous):
        if msg.protected or not previous or previous.protected:
            return False
        restored = False
        if previous.media == msg.media:
            for key in ("OCR", "OCR版本", "OCR裝置", "PDF", "文件", "座標", "擷取狀態", "附件已擷取"):
                if key in previous.evidence and key not in msg.evidence:
                    msg.evidence[key] = previous.evidence[key]
                    restored = True
        if not short and msg.links == previous.links:
            for key in ("展開網址", "短網址狀態"):
                if previous.evidence.get(key) and key not in msg.evidence:
                    msg.evidence[key] = previous.evidence[key]
        return restored

    async def enrich(self, source, msg, raw, ctl, media, short, ocr, *, recognize=False):
        if msg.protected:
            return
        if msg.links:
            statuses = {}
            for url in msg.links[:20]:
                try:
                    host = urlsplit(url).hostname
                    address, coords = map_evidence(url)
                    if address or coords:
                        statuses[url] = "由地圖網址辨識線索"
                    elif host in SHORT_HOSTS:
                        statuses[url] = "待官方重新導向" if short else "未啟用第一方短網址展開"
                    elif msg.evidence.get("預覽") and (url == msg.evidence.get("預覽網址") or len(msg.links) == 1):
                        statuses[url] = "採用 Telegram 已保存的預覽"
                    else:
                        statuses[url] = "Telegram 無可用預覽或地名線索，已保留原始網址"
                except ValueError:
                    statuses[url] = "網址格式無法解析，已保留原始網址"
            msg.evidence["網址解析"] = statuses
        if short:
            for url in msg.links[:8]:
                try:
                    if urlsplit(url).hostname in SHORT_HOSTS:
                        expanded = await asyncio.to_thread(expand_short, url)
                        if expanded:
                            if expanded not in msg.evidence.setdefault("展開網址", []):
                                msg.evidence["展開網址"].append(expanded)
                            address, coords = map_evidence(expanded)
                            msg.evidence["網址解析"][url] = "已展開官方連結" if address or coords else "已展開，無可用地點線索"
                        else:
                            msg.evidence["短網址狀態"] = "官方重新導向未提供可用連結"
                            msg.evidence["網址解析"][url] = msg.evidence["短網址狀態"]
                except (OSError, ValueError) as exc:
                    msg.evidence["短網址狀態"] = f"無法展開（{type(exc).__name__}）"
                    msg.evidence["網址解析"][url] = msg.evidence["短網址狀態"]
        mime, name = msg.media.get("mime", ""), msg.media.get("name", "").lower()
        readable = (msg.media.get("kind") == "photo" or mime.startswith("image/") or
                    mime == "application/pdf" or name.endswith((".pdf", ".docx", ".xlsx")))
        if not media or not readable:
            return
        has_ocr = "OCR" in msg.evidence
        existing = bool(set(msg.evidence) & {"PDF", "文件", "座標", "OCR", "附件已擷取"})
        if not recognize and existing and (not ocr or has_ocr or not (
                msg.media.get("kind") == "photo" or mime.startswith("image/"))):
            return
        estimate = msg.media.get("size") or max(
            (item.get("位元組") or max(item.get("漸進位元組") or [0]) for item in msg.media.get("details", [])),
            default=0,
        )
        if not (0 < estimate <= MAX_ANALYSIS_BYTES):
            msg.evidence["擷取狀態"] = "附件大小不明或超過本機解析上限"
            return
        try:
            data = await self.read(ctl, lambda: self.api.media_bytes(source, raw, msg))
            if data and len(data) <= MAX_ANALYSIS_BYTES:
                extra = await asyncio.to_thread(attachment_evidence, data, msg.media, ocr)
                msg.evidence["附件已擷取"] = True
                if ocr and "OCR" in extra and msg.media.get("id"):
                    key = self.ocr_key(ocr, msg)
                    self.store.cache_ocr(self.scope(source), key, extra["OCR"])
                    extra["OCR版本"] = key
                    extra["OCR裝置"] = ocr.actual_device
                for key, value in extra.items():
                    if key == "座標":
                        msg.evidence.setdefault(key, []).extend(value)
                    else:
                        msg.evidence[key] = value
        except Cancelled:
            raise
        except Exception as exc:
            msg.evidence["擷取狀態"] = f"附件無法解析（{type(exc).__name__}）"

    def assign(self, source, ids, topic):
        selected = set(ids)
        scope = self.scope(source)
        for group in groups(self.store.items(scope)):
            if any(msg.id in selected for msg, _, _ in group):
                _, label, _ = group[0]
                label = replace(label, topic=topic, score=1.0, reasons=("人工指定",))
                self.store.labels(scope, [msg.id for msg, _, _ in group], label)

    def reclassify(self, source):
        scope = self.scope(source)
        rules = self.store.rules(scope)
        items = self.store.items(scope)
        for group in groups(items):
            if any(row["manual"] for _, _, row in group):
                continue
            messages = [msg for msg, _, _ in group]
            label = self.classifier.classify(messages, rules)
            self.store.ingest(scope, [(msg, label) for msg in messages])

    def merge(self, source, names, target):
        scope = self.scope(source)
        rules = self.store.rules(scope)
        for name in names:
            current, visited = target, {name}
            while current:
                if current in visited:
                    raise ValueError("分類合併規則不可循環。")
                visited.add(current)
                current = rules.get(current, ("", None))[1]
        ids = [msg.id for msg, label, row in self.rows(source) if label.topic in names and row["manual"]]
        for name in names:
            self.store.save_rule(scope, name, rules.get(name, ("", None))[0], target)
        self.assign(source, ids, target)
        self.reclassify(source)

    def digest(self, items):
        payload = [(m.id, m.date, m.text, m.media, m.links, m.entities, m.protected, m.service, m.album, c.topic,
                    row["status"], row["dest"], row["topic"], row["sent_category"]) for m, c, row in items]
        return hashlib.sha256(dump(payload).encode()).hexdigest()

    def plan_digest(self, source, target, items):
        scope = self.scope(source)
        settings = self.store.topic_options(scope, target.id)
        return hashlib.sha256(dump((self.pair(source, target), settings, self.digest(items))).encode()).hexdigest()

    async def dry_summary(self, source, target, items, ctl):
        from .report import primary_category
        result = {"合計": len(items), "可嘗試轉傳": 0, "已複製": 0, "預計新增": 0,
                  "預計重複略過": 0, "系統服務": 0, "不可轉傳": 0, "已知失敗": 0,
                  "待確認送出": 0, "待分類": 0,
                  "各分類": dict(Counter(primary_category(c, row) for m, c, row in items if not m.service)),
                  "明細": [], "預計新話題": [], "既有話題": [], "話題待核對": []}
        reasons = Counter()
        channel_protected = source.id in getattr(self.api, "no_forward", ())
        planned_topics = set()
        for batch in groups(items):
            messages = [m for m, _, _ in batch]
            partly_sent = any(row["status"] == "sent" for _, _, row in batch)
            for msg, label, row in batch:
                result["待分類"] += primary_category(label, row) == PENDING and not msg.service
                status = row["status"]
                if status == "sent":
                    key, reason = "預計重複略過", ""
                    result["已複製"] += 1
                elif msg.service:
                    key, reason = "系統服務", msg.attributes.get("系統事件") or "Telegram 系統服務訊息"
                elif channel_protected or msg.protected or any(m.protected for m in messages):
                    key, reason = "不可轉傳", "來源或相簿成員禁止轉傳"
                elif status == "uncertain":
                    key, reason = "待確認送出", row["note"] or "必須先核對目的地"
                elif status in {"failed", "blocked"}:
                    key, reason = "已知失敗", row["note"] or "已記錄的失敗"
                elif partly_sent or (msg.album and len(batch) < 2):
                    key, reason = "不可轉傳", "相簿成員不足或部分已轉傳"
                else:
                    key, reason = "預計新增", ""
                    planned_topics.add(label.topic)
                result[key] += 1
                if not msg.service and not msg.protected and key != "不可轉傳":
                    result["可嘗試轉傳"] += 1
                if reason:
                    result["明細"].append({"來源 ID": msg.id, "狀態": key, "原因": reason})
                    reasons[reason] += 1
        result["原因統計"] = dict(reasons)
        result["分類比例"] = {name: round(count / max(1, len(items) - result["系統服務"]) * 100, 1)
                             for name, count in result["各分類"].items()}
        for name in sorted(planned_topics):
            try:
                ident = await self.read(ctl, lambda topic=name: self.api.find_topic(target, topic))
            except ValueError:
                result["話題待核對"].append(name)
                continue
            result["既有話題" if ident else "預計新話題"].append(name)
        return result

    @staticmethod
    def confirmation(source, target, mode):
        return f"{'正式複製' if mode == LIVE else '測試複製'} {source.id} > {target.id}"

    async def migrate(self, source, target, mode=DRY, confirmation="", ctl=None, retry=False):
        ctl = ctl or Control()
        pair = self.pair(source, target)
        if mode not in {DRY, TEST, LIVE}:
            raise ValueError("無效的搬移模式。")
        if not self.store.scan_state(self.scope(source))[1]:
            raise ValueError("請先完成來源掃描。")
        await self.read(ctl, lambda: self.api.preflight(source, target))
        items = self.rows(source, target)
        digest = self.plan_digest(source, target, items)
        if mode == DRY:
            result = await self.dry_summary(source, target, items, ctl)
            self.dry_plans[pair] = digest
            ctl.update(100, f"Dry Run：共 {len(items)} 則，預計新增 {result['預計新增']} 則。")
            return result
        if not items:
            raise ValueError("來源沒有已掃描的訊息。")
        if self.dry_plans.get(pair) != digest:
            raise ValueError("請對目前的掃描與分類執行 Dry Run。")
        if confirmation != self.confirmation(source, target, mode):
            raise ValueError("必須輸入完整確認字串。")
        self.store.mode_ok(pair, mode)
        if mode == TEST and sum(not m.service for m, _, _ in items) > 30:
            raise ValueError("測試來源上限為 30 則一般訊息，請使用獨立的小型測試頻道。")
        if mode == LIVE and not self.store.can_live(pair):
            raise ValueError("正式複製須先通過獨立測試頻道的實際複製和完整性驗證。")
        # A restarted run can have server-confirmed copies awaiting readback.
        if any(row["status"] == "sent" and not row["result"] for _, _, row in items):
            await self.verify(source, target, ctl)
        self.store.run(pair, mode)
        self.store.run_finished(pair, False, False)
        skipped = done = 0
        sent_before = self.store.total_sent(pair)
        self.store.set_setting(f"new-sends:{pair}", "0")
        self.store.set_setting(f"skips:{pair}", "0")
        try:
            for batch in groups(items):
                await ctl.checkpoint()
                messages = [msg for msg, _, _ in batch]
                ids = [msg.id for msg in messages]
                rows = self.store.deliveries(pair, ids)
                statuses = {row["status"] for row in rows if row}
                if statuses == {"sent"} and all(rows):
                    skipped += len(ids)
                elif "uncertain" in statuses:
                    resolved = await self.reconcile(source, target, pair, messages, rows, ctl)
                    if not resolved and not retry:
                        raise ValueError("有送出結果待確認，已暫停搬移。請查看驗證報告。")
                elif "sent" in statuses:
                    # An incremental scan found more members of an already-sent album.
                    missing = [mid for mid, row in zip(ids, rows) if not row or row["status"] != "sent"]
                    self.store.outcome(pair, missing, "blocked", "相簿在既有成員送出後新增或揭露更多成員")
                elif any(msg.service for msg in messages):
                    self.store.outcome(pair, ids, "blocked", "Telegram 系統服務訊息")
                elif any(msg.protected for msg in messages):
                    self.store.outcome(pair, ids, "blocked", "來源或相簿成員禁止轉傳")
                elif messages[0].album and len(messages) < 2:
                    self.store.outcome(pair, ids, "blocked", "只找到一個來源相簿成員，未拆開轉傳")
                elif ("failed" in statuses or "blocked" in statuses) and not retry:
                    pass
                else:
                    await self.send_batch(source, target, pair, batch[0][1].topic, messages, ctl)
                done += len(ids)
                ctl.update(int(done * 100 / len(items)), f"已處理 {done}/{len(items)} 則，既有成功紀錄略過 {skipped} 則")
        finally:
            self.store.set_setting(f"skips:{pair}", str(skipped))
            self.store.set_setting(f"new-sends:{pair}", str(self.store.total_sent(pair) - sent_before))
        self.store.run_finished(pair, True, False)
        return skipped

    async def topic(self, source, target, pair, name, ctl):
        account, _, destination = pair
        record = self.store.topic(account, destination, name)
        if record["id"]:
            await self.read(ctl, lambda: self.api.check_topic(target, record["id"]))
            if hasattr(self.api, "topic_info"):
                info = await self.read(ctl, lambda: self.api.topic_info(target, [record["id"]]))
                if info.get(record["id"]) != (name, False):
                    raise ValueError("紀錄中的目的地話題已改名，請重新核對。")
            return record["id"]
        existing = await self.read(ctl, lambda: self.api.find_topic(target, name))
        if existing:
            self.store.topic_done(account, destination, name, existing)
            return existing
        if record["attempted"]:
            raise ValueError("Topic 建立結果待確認。請在 Telegram 核對後以同名開啟 Topic。")
        while True:
            await ctl.checkpoint()
            await ctl.cooldown(self.store, account)
            self.store.topic_attempt(account, destination, name, True)
            try:
                created = await self.api.create_topic(source, target, name, record["random"])
            except Flood as exc:
                self.store.topic_attempt(account, destination, name, False)
                self.store.flood(account, exc.seconds)
                continue
            except Rejected:
                self.store.topic_attempt(account, destination, name, False)
                raise
            break
        if not created:
            created = await self.read(ctl, lambda: self.api.find_topic(target, name))
        if not created:
            raise ValueError("無法確認新 Topic 的 ID。")
        self.store.topic_done(account, destination, name, created)
        return created

    async def send_batch(self, source, target, pair, name, messages, ctl):
        ids = [msg.id for msg in messages]
        try:
            await self.read(ctl, lambda: self.api.preflight(source, target))
            current = await self.read(ctl, lambda: self.api.get(source, ids))
            if any(mid not in current for mid in ids):
                raise Rejected("來源訊息已無法讀取")
            if any(current[mid].protected for mid in ids):
                self.store.outcome(pair, ids, "blocked", "來源目前禁止轉傳")
                return
            if messages[0].album:
                related = await self.read(ctl, lambda: self.api.get(
                    source, range(max(1, ids[0] - 18), ids[-1] + 19),
                ))
                if {m.id for m in related.values() if m.album == messages[0].album} != set(ids):
                    raise Rejected("此相簿有其他來源成員，請確認日期範圍並完整重掃")
            for previous in messages:
                new = current[previous.id]
                if (previous.text, previous.links, previous.media, previous.album, previous.entities) != (
                        new.text, new.links, new.media, new.album, new.entities):
                    raise Rejected("來源自掃描後已變更，請完整重掃後重試")
            topic = await self.topic(source, target, pair, name, ctl)
        except (Rejected, ValueError) as exc:
            self.store.outcome(pair, ids, "failed", str(exc))
            return
        while True:
            baseline = await self.read(ctl, lambda: self.api.latest(target))
            rows = self.store.reserve(pair, messages, name, topic, baseline)
            if not all(row and row["status"] == "uncertain" and row["topic"] == topic for row in rows):
                raise RuntimeError("無法保留傳送狀態。")
            try:
                mapped = await self.api.forward(source, target, rows)
            except Flood as exc:
                self.store.flood(pair[0], exc.seconds)
                self.store.outcome(pair, ids, "failed", "Telegram 限流／等待後可重試")
                continue
            except Rejected as exc:
                status = "blocked" if str(exc) == "CHAT_FORWARDS_RESTRICTED" else "failed"
                self.store.outcome(pair, ids, status, str(exc))
                return
            except Exception as exc:
                self.store.outcome(pair, ids, "uncertain", f"傳送結果未知（{type(exc).__name__}）")
                raise ValueError("Telegram 回應中斷。再次啟動會先核對目的地。") from None
            break
        valid = {mid: dest for mid, dest in mapped.items() if mid in ids and isinstance(dest, int) and dest > baseline}
        if len(set(valid.values())) != len(valid):
            valid = {}
        if valid:
            self.store.outcome(pair, valid, "sent", mappings=valid)
        missing = set(ids) - valid.keys()
        if missing:
            self.store.outcome(pair, missing, "uncertain", "Telegram 回應缺少目的地 ID")
            rows = self.store.deliveries(pair, ids)
            if not await self.reconcile(source, target, pair, messages, rows, ctl):
                raise ValueError("Telegram 回應缺少目的地 ID。請查看報告。")

    async def reconcile(self, source, target, pair, messages, rows, ctl):
        uncertain = [(msg, row) for msg, row in zip(messages, rows) if row and row["status"] == "uncertain"]
        if not uncertain:
            return False
        first = uncertain[0][1]
        if any(row["baseline"] != first["baseline"] or row["topic"] != first["topic"] for _, row in uncertain):
            return False
        candidates = await self.read(ctl, lambda: self.api.candidates(target, first["topic"], first["baseline"]))
        occupied = {row["dest"] for row in rows if row and row["dest"]}
        mapped = {}
        for msg, row in uncertain:
            original = Message(**unpack(row["snapshot"])) if row["snapshot"] else msg
            matches = [candidate for candidate in candidates if candidate.id not in occupied
                       and tuple(candidate.origin or ()) == (source.id, msg.id)
                       and not compare(original, candidate, row["topic"])["問題"]]
            if len(matches) == 1:
                mapped[msg.id] = matches[0].id
                occupied.add(matches[0].id)
        if mapped:
            self.store.outcome(pair, mapped, "sent", "已從目的地以來源標頭與內容核對", mappings=mapped)
        return len(mapped) == len(uncertain)

    async def verify(self, source, target, ctl):
        pair = self.pair(source, target)
        await self.read(ctl, lambda: self.api.preflight(source, target))
        items = self.rows(source, target)
        run = self.store.get_run(pair)
        if run:
            self.store.run_finished(pair, run["completed"], False)
        self.store.clear_results(pair)
        topic_names = {}
        if hasattr(self.api, "topic_info"):
            keys = sorted({row["topic"] for _, _, row in items if row["topic"]})
            for start in range(0, len(keys), 100):
                info = await self.read(ctl, lambda part=keys[start:start + 100]: self.api.topic_info(target, part))
                topic_names.update(info)
        checked, results, processed = {}, {}, 0
        for batch in groups(items):
            await ctl.checkpoint()
            ids = [msg.id for msg, _, _ in batch]
            rows = self.store.deliveries(pair, ids)
            if any(row and row["status"] == "uncertain" for row in rows):
                await self.reconcile(source, target, pair, [m for m, _, _ in batch], rows, ctl)
                rows = self.store.deliveries(pair, ids)
            paired = [(msg, row) for (msg, _, _), row in zip(batch, rows) if row and row["dest"]]
            if paired:
                original_ids = [msg.id for msg, _ in paired]
                copies_ids = [row["dest"] for _, row in paired]
                originals = await self.read(ctl, lambda ids=original_ids: self.api.get(source, ids))
                copies = await self.read(ctl, lambda ids=copies_ids: self.api.get(target, ids))
                for msg, row in paired:
                    original, copy = originals.get(msg.id), copies.get(row["dest"])
                    details = compare(original, copy, row["topic"])
                    sent = Message(**unpack(row["snapshot"])) if row["snapshot"] else msg
                    if original and (original.text, original.links, original.media, original.entities, original.album) != (
                            sent.text, sent.links, sent.media, sent.entities, sent.album):
                        details["問題"].append("來源與搬移時的版本不同")
                    if copy and copy.topic in topic_names:
                        details["目的地實際話題"] = topic_names[copy.topic][0]
                    results[msg.id] = details
                    checked[msg.id] = row
                if batch[0][0].album:
                    album_ids = [copies[r["dest"]].album for _, r in paired if r["dest"] in copies]
                    if (len(album_ids) < 2 or len(album_ids) != len(batch) or not album_ids[0] or
                            len(set(album_ids)) != 1 or
                            [r["dest"] for _, r in paired] != sorted(r["dest"] for _, r in paired)):
                        for msg, _ in paired:
                            results[msg.id]["問題"].append("相簿群組、成員或相簿內順序不符")
            processed += len(batch)
            ctl.update(int(processed * 100 / max(1, len(items))), f"已檢查 {processed}/{len(items)} 則")
        highest = 0
        for msg, _, _ in items:
            if msg.id not in checked:
                continue
            dest = checked[msg.id]["dest"]
            if dest <= highest:
                results[msg.id]["無法保留"].append("全域原始順序（可能是後續重試或增量補件）")
            highest = max(highest, dest)
        self.store.results(pair, results)
        fixture = [msg for msg, _, _ in items if not msg.service]
        passed = bool(fixture) and all(msg.id in checked and not results[msg.id]["問題"] for msg in fixture)
        tested = (passed and any(m.text and not m.media for m in fixture)
                  and any(m.media.get("kind") in {"document", "photo"} for m in fixture)
                  and any(m.album for m in fixture))
        if run:
            fulfilled = tested if run["mode"] == TEST else passed
            self.store.run_finished(pair, run["completed"], bool(fulfilled and run["completed"]))
        return len(checked), sum(not value["問題"] for value in results.values()), bool(tested and run and run["completed"])

    async def archive_media(self, source, folder, ctl, *, hash_files=True, resume=False):
        source = await self.read(ctl, lambda: self.api.refresh(source))
        if not source.broadcast or source.public:
            raise ValueError("請選擇私人廣播頻道。")
        _, ready = self.store.scan_state(self.scope(source))
        if not ready:
            raise ValueError("請先完成來源掃描。")
        items = self.rows(source)
        upper = max((msg.id for msg, _, _ in items), default=0)
        known = {msg.id: msg for msg, _, _ in items if msg.media.get("kind") in {"photo", "document"}}
        from .backup import BackupProgress
        identity = (*self.scope(source), hashlib.sha256(dump(
            [(mid, msg.media, msg.protected) for mid, msg in known.items()]
        ).encode()).hexdigest())
        progress = await asyncio.to_thread(BackupProgress, folder, identity, known, ctl, hash_files, resume)
        progress.show()
        media = folder / "media"
        while upper > 0:
            iterator = self.api.history(source, 0, upper, datetime(1970, 1, 1, tzinfo=UTC))
            try:
                while True:
                    await ctl.checkpoint()
                    try:
                        msg, raw = await anext(iterator)
                    except StopAsyncIteration:
                        upper = 0
                        break
                    if msg.id in known and msg.id not in progress.complete:
                        snapshot = known[msg.id]
                        if snapshot.media != msg.media:
                            record = {"來源 ID": msg.id, "狀態": "掃描後來源附件已變更"}
                        else:
                            record = await self.archive_one(source, raw, msg, media, ctl, progress)
                        progress.complete[msg.id] = record
                        await asyncio.to_thread(progress.save)
                        progress.show()
                    upper = msg.id - 1
            except Flood as exc:
                self.store.flood(self.api.account, exc.seconds)
                await ctl.cooldown(self.store, self.api.account)
            finally:
                await iterator.aclose()
        for mid in known.keys() - progress.complete.keys():
            progress.complete[mid] = {"來源 ID": mid, "狀態": "來源已無法讀取"}
        await asyncio.to_thread(progress.save)
        progress.show()
        return [progress.complete[mid] for mid in known]

    async def archive_one(self, source, raw, msg, folder, ctl, tracker):
        from .backup import DiskFull, disk_error, free_after_path
        from .report import attachment_name, attachment_record
        if msg.protected:
            return {"來源 ID": msg.id, "狀態": "受保護，未下載"}
        destination = folder / f"{msg.id}.part"
        final = folder / attachment_name(msg)
        if final.exists() or final.is_symlink() or destination.is_symlink():
            return {"來源 ID": msg.id, "狀態": "已有同名檔案，保留現有檔案供人工核對"}
        expected = msg.media.get("size") or 0
        name = msg.media.get("name") or f"訊息 {msg.id}"
        free = await asyncio.to_thread(free_after_path, folder, expected)
        tracker.show(name, 0, expected, free)

        async def progress(written, total):
            await ctl.checkpoint()
            free = await asyncio.to_thread(free_after_path, folder, (total or expected) - written)
            tracker.show(name, written, total or expected, free)

        try:
            actual = await self.read(ctl, lambda: self.api.backup_media(source, raw, msg, destination, progress))
            if not actual or Path(actual) != destination:
                raise OSError("attachment unavailable")
            return await asyncio.to_thread(attachment_record, msg, destination, tracker.hash_files)
        except Cancelled:
            raise
        except Exception as exc:
            if disk_error(exc):
                raise DiskFull() from None
            return {"來源 ID": msg.id, "狀態": f"附件備份失敗（{type(exc).__name__}）"}
        finally:
            destination.unlink(missing_ok=True)


def new_output(root, prefix):
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%fZ")
    result = Path(root) / f"{prefix}-{stamp}"
    result.mkdir(parents=True, exist_ok=False)
    return result
