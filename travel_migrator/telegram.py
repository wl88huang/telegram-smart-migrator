import asyncio
from collections.abc import AsyncIterator
from datetime import datetime

from telethon import TelegramClient, errors, functions, types, utils

from .classify import link_provider, urls
from .model import (
    Flood,
    Message,
    Peer,
    Rejected,
    RemovalPermit,
    fingerprint,
    validate_pair,
)

DEFINITE_REJECTIONS = {
    "ALLOW_PAYMENT_REQUIRED", "CHANNEL_PRIVATE", "CHAT_ADMIN_REQUIRED", "CHAT_FORWARDS_RESTRICTED",
    "CHAT_GUEST_SEND_FORBIDDEN", "CHAT_RESTRICTED", "CHAT_WRITE_FORBIDDEN", "GROUPED_MEDIA_INVALID",
    "MEDIA_EMPTY", "MEDIA_FILE_INVALID", "MESSAGE_ID_INVALID", "MSG_ID_INVALID", "PREMIUM_ACCOUNT_REQUIRED",
    "SLOWMODE_MULTI_MSGS_DISABLED", "TOPIC_CLOSED", "TOPIC_DELETED", "USER_BANNED_IN_CHANNEL",
}
DEFINITE_TYPES = {
    cls: code for code, cls in errors.rpcerrorlist.rpc_errors_dict.items()
    if code in DEFINITE_REJECTIONS or code.startswith("CHAT_SEND_")
}


def peer_of(entity):
    return Peer(
        utils.get_peer_id(entity), entity.title, bool(getattr(entity, "broadcast", False)),
        bool(getattr(entity, "forum", False) and getattr(entity, "megagroup", False)),
        bool(getattr(entity, "username", None) or any(
            u.active for u in (getattr(entity, "usernames", None) or [])
        )),
        getattr(entity, "participants_count", None),
    )


def json_value(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_value(item) for item in value]
    if isinstance(value, bytes):
        return value.hex()
    return value


def normalize(raw, parent, noforwards=False):
    protected = bool(noforwards or getattr(raw, "noforwards", False))
    text = "" if protected else (getattr(raw, "message", None) or "")
    entities = getattr(raw, "entities", None) or []
    links = [] if protected else list(dict.fromkeys([
        *urls(text), *(e.url for e in entities if isinstance(e, types.MessageEntityTextUrl)),
    ]))
    media = getattr(raw, "media", None)
    document = getattr(media, "document", None)
    photo = getattr(media, "photo", None)
    metadata = {}
    evidence = {}
    if providers := list(dict.fromkeys(filter(None, map(link_provider, links)))):
        evidence["連結來源"] = providers
    if isinstance(document, types.Document):
        name = next((a.file_name for a in document.attributes if isinstance(a, types.DocumentAttributeFilename)), "")
        metadata = {"kind": "document", "id": document.id, "mime": document.mime_type,
                    "name": name, "size": document.size}
        if name and not protected:
            evidence["檔名"] = name
    elif isinstance(photo, types.Photo):
        sizes = [{"型態": size.type, "寬": getattr(size, "w", None), "高": getattr(size, "h", None),
                  "位元組": getattr(size, "size", None), "漸進位元組": getattr(size, "sizes", None)}
                 for size in photo.sizes if isinstance(size, (types.PhotoSize, types.PhotoSizeProgressive))]
        metadata = {"kind": "photo", "id": photo.id, "details": sizes}
    elif isinstance(media, types.MessageMediaWebPage):
        webpage = media.webpage
        if not protected:
            evidence["預覽"] = " ".join(
                getattr(webpage, key, None) or "" for key in ("site_name", "title", "description")
            ).strip()
            if getattr(webpage, "url", None):
                evidence["展開網址"] = [webpage.url]
                evidence["預覽網址"] = webpage.url
    elif media and not isinstance(media, types.MessageMediaEmpty):
        metadata = {"kind": type(media).__name__}
        geo = getattr(media, "geo", None)
        if isinstance(geo, types.GeoPoint) and not protected:
            evidence["座標"] = [(geo.lat, geo.long)]
            metadata["details"] = [geo.lat, geo.long]
        if isinstance(media, types.MessageMediaVenue) and not protected:
            evidence["預覽"] = f"{media.title} {media.address}"
        if isinstance(media, types.MessageMediaPoll):
            metadata["id"] = media.poll.id
    fwd = getattr(raw, "fwd_from", None)
    origin = None
    if fwd and fwd.from_id is not None and fwd.channel_post is not None:
        origin = (utils.get_peer_id(fwd.from_id), fwd.channel_post)
    reply = getattr(raw, "reply_to", None)
    reply_id = getattr(reply, "reply_to_msg_id", None)
    topic = None
    if getattr(reply, "forum_topic", False):
        topic = reply.reply_to_top_id or reply_id
    elif parent.forum:
        topic = 1
    attribute_names = ("views", "forwards", "replies", "reactions", "edit_date", "post_author", "pinned")
    attributes = {}
    for key in attribute_names:
        value = getattr(raw, key, None)
        if value:
            attributes[key] = json_value(value.to_dict() if hasattr(value, "to_dict") else value)
    reference_peer = getattr(reply, "reply_to_peer_id", None)
    if reference_peer and utils.get_peer_id(reference_peer) != parent.id:
        attributes["跨聊天回覆"] = [utils.get_peer_id(reference_peer), reply_id]
        reply_id = None
    if isinstance(raw, types.MessageService):
        attributes["系統事件"] = type(raw.action).__name__
    if fwd and fwd.date:
        attributes["轉傳標頭日期"] = fwd.date.isoformat()
    if parent.id < -1000000000000:
        channel_id, _ = utils.resolve_id(parent.id)
        original_link = f"https://t.me/c/{channel_id}/{raw.id}"
    else:
        original_link = ""
    return Message(
        id=raw.id, date=raw.date.isoformat(), text=text, links=links, evidence=evidence, media=metadata,
        album=getattr(raw, "grouped_id", None), reply=reply_id, protected=protected,
        service=isinstance(raw, types.MessageService), topic=topic, origin=origin,
        original_link=original_link, entities=[] if protected else [json_value(e.to_dict()) for e in entities],
        attributes=attributes,
    )


def flood_error(exc):
    waits = (errors.FloodWaitError, errors.FloodPremiumWaitError, errors.SlowModeWaitError, errors.FloodTestPhoneWaitError)
    return Flood(exc.seconds) if isinstance(exc, waits) else None


class Telegram:
    def __init__(self, path, api_id, api_hash):
        self.client = TelegramClient(
            str(path), api_id, api_hash, flood_sleep_threshold=0,
            request_retries=0, connection_retries=2, raise_last_call_error=True,
            receive_updates=False,
        )
        self.account = None
        self.entities = {}
        self.chat_entities = {}
        self.no_forward = set()

    async def call(self, operation, *, write=False, timeout=45):
        try:
            async with asyncio.timeout(timeout):
                return await operation()
        except errors.RPCError as exc:
            if wait := flood_error(exc):
                raise wait from None
            code = DEFINITE_TYPES.get(type(exc), getattr(exc, "message", "").upper())
            if write and (code in DEFINITE_REJECTIONS or code.startswith("CHAT_SEND_")):
                raise Rejected(code) from None
            raise

    async def dialogs(self):
        values = await self.call(self.client.get_dialogs)
        return [self.remember(dialog.entity) for dialog in values if dialog.is_group or dialog.is_channel]

    def remember(self, entity):
        value = peer_of(entity)
        self.entities[value.id] = utils.get_input_peer(entity)
        self.chat_entities[value.id] = entity
        if getattr(entity, "noforwards", False):
            self.no_forward.add(value.id)
        else:
            self.no_forward.discard(value.id)
        return value

    async def refresh(self, peer):
        entity = await self.call(lambda: self.client.get_entity(self.entities[peer.id]))
        current = self.remember(entity)
        if current.id != peer.id or getattr(entity, "left", False):
            raise ValueError("帳號目前無法使用這個聊天。")
        return current

    async def preflight(self, source, target):
        validate_pair(source, target)
        validate_pair(await self.refresh(source), await self.refresh(target))

    async def member_count(self, source, target):
        await self.preflight(source, target)
        peer = self.entities[target.id]
        try:
            info = await self.call(lambda: self.client(functions.channels.GetFullChannelRequest(
                types.InputChannel(peer.channel_id, peer.access_hash),
            )))
        except (errors.ChannelPrivateError, errors.ChatAdminRequiredError):
            return None
        return getattr(info.full_chat, "participants_count", None)

    async def latest(self, peer):
        rows = await self.call(lambda: self.client.get_messages(self.entities[peer.id], limit=1))
        return rows[0].id if rows else 0

    async def history(self, peer, low, high, start) -> AsyncIterator[tuple]:
        if high <= low:
            return
        iterator = self.client.iter_messages(
            self.entities[peer.id], min_id=low, max_id=high + 1, reverse=False, wait_time=1,
        )
        while True:
            try:
                raw = await self.call(lambda: anext(iterator))
            except StopAsyncIteration:
                return
            if raw.date < start:
                return
            yield normalize(raw, peer, peer.id in self.no_forward), raw

    async def get(self, peer, ids):
        if not ids:
            return {}
        requested = set(ids)
        result = {}
        ordered = sorted(requested)
        for start in range(0, len(ordered), 100):
            part = ordered[start:start + 100]
            data = await self.call(lambda chunk=part: self.client.get_messages(self.entities[peer.id], ids=chunk))
            for raw in data:
                if not raw or not raw.date:
                    continue
                if raw.id not in requested or utils.get_peer_id(raw.peer_id) != peer.id:
                    raise ValueError("Telegram 回傳訊息與指定聊天或 ID 不符。")
                result[raw.id] = normalize(raw, peer, peer.id in self.no_forward)
        return result

    async def allow_download(self, peer, raw, message):
        current = await self.refresh(peer)
        if not current.broadcast or current.public or utils.get_peer_id(raw.peer_id) != peer.id:
            raise ValueError("附件來源必須為選取的私人頻道")
        if message.protected or peer.id in self.no_forward or getattr(raw, "noforwards", False):
            raise ValueError("受保護訊息的附件無法下載")

    async def media_bytes(self, peer, raw, message):
        await self.allow_download(peer, raw, message)
        return await self.call(lambda: self.client.download_media(raw, bytes))

    async def backup_media(self, peer, raw, message, destination, progress=None):
        await self.allow_download(peer, raw, message)
        return await self.call(
            lambda: self.client.download_media(raw, str(destination), progress_callback=progress),
            timeout=6 * 3600,
        )

    async def thumbnail(self, peer, mid):
        current = await self.refresh(peer)
        if current.public or not current.broadcast or current.id in self.no_forward:
            return None
        raw = await self.call(lambda: self.client.get_messages(self.entities[peer.id], ids=mid))
        if not raw or raw.date is None:
            return None
        msg = normalize(raw, current)
        if msg.protected or msg.media.get("kind") not in {"photo", "document"}:
            return None
        await self.allow_download(peer, raw, msg)
        return await self.call(lambda: self.client.download_media(raw, bytes, thumb=-1))

    async def topic_info(self, target, ids):
        result = await self.call(lambda: self.client(functions.messages.GetForumTopicsByIDRequest(
            peer=self.entities[target.id], topics=list(ids),
        )))
        return {item.id: (item.title, bool(item.closed or item.hidden))
                for item in result.topics if isinstance(item, types.ForumTopic)}

    async def forum_topics(self, source, target):
        await self.preflight(source, target)
        offset = (None, 0, 0)
        found = {}
        for _ in range(100):
            response = await self.call(lambda cursor=offset: self.client(functions.messages.GetForumTopicsRequest(
                peer=self.entities[target.id], offset_date=cursor[0], offset_id=cursor[1],
                offset_topic=cursor[2], limit=100,
            )))
            topics = [entry for entry in response.topics if isinstance(entry, types.ForumTopic)]
            found.update({item.id: (item.title, bool(item.closed or item.hidden)) for item in topics})
            if not topics or len(found) >= response.count:
                return found
            tail = topics[-1]
            dates = {raw.id: raw.date for raw in response.messages if getattr(raw, "date", None)}
            next_offset = (tail.date if response.order_by_create_date else dates.get(tail.top_message),
                           tail.top_message, tail.id)
            if next_offset == offset or next_offset[0] is None:
                break
            offset = next_offset
        raise ValueError("Telegram 話題清單無法完整分頁，請重新整理。")

    async def reclass_access(self, source, target, *, create=False, remove=False, messages=()):
        await self.preflight(source, target)
        if source.id in self.no_forward and not remove:
            raise ValueError("來源已禁止轉傳。")
        chat = self.chat_entities[target.id]
        if chat.creator:
            return
        admin = chat.admin_rights
        if remove:
            if not getattr(admin, "delete_messages", False):
                raise ValueError("移除舊副本需要目的地管理員的刪除訊息權限。")
            return
        restrictions = (chat.banned_rights, None if admin else chat.default_banned_rights)
        if any(getattr(right, "send_messages", False) for right in restrictions):
            raise ValueError("帳號無法在目的地傳送訊息。")
        if create and not getattr(admin, "manage_topics", False) and any(
            getattr(right, "manage_topics", False) for right in restrictions
        ):
            raise ValueError("帳號無法在目的地建立話題。")
        required = set()
        for message in messages:
            kind, mime = message.media.get("kind"), message.media.get("mime", "")
            if kind == "photo":
                required.update(("send_media", "send_photos"))
            elif kind == "document":
                required.add("send_media")
                required.add("send_videos" if mime.startswith("video/") else
                             "send_audios" if mime.startswith("audio/") else "send_docs")
            elif not kind:
                required.add("send_plain")
        if any(getattr(r, flag, False) for r in restrictions for flag in required):
            raise ValueError("目的地權限不允許重新分類所選的文字或附件類型。")

    async def album_members(self, peer, album, known, topic=None):
        if not album or len(known) < 2:
            return set()
        if peer.broadcast:
            # Re-read the native album's neighborhood, without repeating history indexing or OCR.
            rows = await self.get(peer, range(max(1, min(known) - 64), max(known) + 65))
            return {mid for mid, msg in rows.items() if msg.album == album}
        # Destination album removal is stricter: check every visible history member with this grouped_id.
        ids = set()
        iterator = self.client.iter_messages(self.entities[peer.id])
        while True:
            try:
                raw = await self.call(lambda: anext(iterator))
            except StopAsyncIteration:
                return ids
            if getattr(raw, "grouped_id", None) == album:
                if utils.get_peer_id(raw.peer_id) != peer.id:
                    raise ValueError("目的地相簿訊息屬於其他聊天。")
                if topic is None or normalize(raw, peer, peer.id in self.no_forward).topic == topic:
                    ids.add(raw.id)

    async def _remove_verified_old(self, source, target, permit, guard):
        # Sole Telegram deletion entrypoint. The service issues an exact, single-use permit
        # after comparing the journal, current primary copy and explicit confirmation.
        validate_pair(source, target)
        if (not isinstance(permit, RemovalPermit) or not permit.confirmation or not permit.operation
                or permit.pair != (self.account, source.id, target.id)
                or permit.old_topic == permit.new_topic or not guard(permit)):
            raise ValueError("舊副本移除授權不符。")
        old_ids = [entry[0] for entry in permit.entries]
        new_ids = [entry[2] for entry in permit.entries]
        if (not 0 < len(old_ids) <= 10 or len(set(old_ids + new_ids)) != len(old_ids + new_ids)
                or any(mid <= 0 or mid in {permit.old_topic, permit.new_topic} for mid in old_ids)
                or any(mid <= 0 for mid in new_ids)):
            raise ValueError("舊副本移除 ID 無效。")
        await self.reclass_access(source, target, remove=True)
        topics = await self.topic_info(target, (permit.old_topic, permit.new_topic))
        if (topics.get(permit.old_topic, (None,))[0] != permit.old_name
                or topics.get(permit.new_topic) != (permit.new_name, False)):
            raise ValueError("話題已變更，請再次核對。")
        found = await self.get(target, old_ids + new_ids)
        for old_id, old_hash, new_id, new_hash in permit.entries:
            old, new = found.get(old_id), found.get(new_id)
            if (not old or not new or old.service or new.service or old.protected or new.protected
                    or old.topic != permit.old_topic or new.topic != permit.new_topic
                    or fingerprint(old) != old_hash or fingerprint(new) != new_hash):
                raise ValueError("舊副本或新副本已變更，停止移除。")
        for ids in (old_ids, new_ids):
            albums = {found[mid].album for mid in ids}
            if (len(ids) > 1 or albums != {None}) and (
                    len(albums) != 1 or not found[ids[0]].album
                    or await self.album_members(target, found[ids[0]].album, ids, found[ids[0]].topic) != set(ids)):
                raise ValueError("相簿成員不完整，停止整組移除。")
        await self.reclass_access(source, target, remove=True)
        peer = self.entities[target.id]
        if (not isinstance(peer, types.InputPeerChannel) or utils.get_peer_id(peer) != target.id
                or not guard(permit)):
            raise ValueError("刪除目標與目的地群組不符。")
        await self.call(lambda: self.client(functions.channels.DeleteMessagesRequest(
            types.InputChannel(peer.channel_id, peer.access_hash), old_ids,
        )), write=True)

    async def find_topic(self, target, name):
        result = await self.call(lambda: self.client(functions.messages.GetForumTopicsRequest(
            peer=self.entities[target.id], offset_date=None, offset_id=0, offset_topic=0, limit=100, q=name,
        )))
        candidates = [entry for entry in result.topics if isinstance(entry, types.ForumTopic)
                      and entry.title == name]
        if len(candidates) > 1 or (len(result.topics) >= 100 and getattr(result, "count", 0) > 100):
            raise ValueError("找到多個相同名稱或過多符合的 Topic，請調整分類名稱。")
        if candidates and candidates[0].closed:
            raise ValueError("目的地已有同名但已關閉的 Topic。")
        return candidates[0].id if candidates else None

    async def check_topic(self, target, topic):
        result = await self.call(lambda: self.client(functions.messages.GetForumTopicsByIDRequest(
            peer=self.entities[target.id], topics=[topic],
        )))
        if not any(isinstance(entry, types.ForumTopic) and entry.id == topic and not entry.closed
                   for entry in result.topics):
            raise ValueError("已設定的目的地 Topic 已不存在或已關閉。")

    async def create_topic(self, source, target, name, random_id):
        await self.preflight(source, target)
        result = await self.call(lambda: self.client(functions.messages.CreateForumTopicRequest(
            peer=self.entities[target.id], title=name, random_id=random_id,
        )), write=True)
        updates = getattr(result, "updates", [])
        mapped = [
            u.id for u in updates if isinstance(u, types.UpdateMessageID) and u.random_id == random_id
        ]
        created = [
            u.message.id for u in updates
            if isinstance(u, types.UpdateNewChannelMessage)
            and utils.get_peer_id(u.message.peer_id) == target.id
            and isinstance(getattr(u.message, "action", None), types.MessageActionTopicCreate)
            and u.message.action.title == name
        ]
        candidates = set(mapped + created)
        return next(iter(candidates)) if len(candidates) == 1 else None

    async def forward(self, source, target, rows):
        await self.preflight(source, target)
        if source.id in self.no_forward:
            raise Rejected("CHAT_FORWARDS_RESTRICTED")
        result = await self.call(lambda: self.client(functions.messages.ForwardMessagesRequest(
            from_peer=self.entities[source.id], to_peer=self.entities[target.id],
            id=[r["id"] for r in rows], random_id=[r["random"] for r in rows],
            top_msg_id=None if rows[0]["topic"] == 1 else rows[0]["topic"],
        )), write=True)
        requested = {r["random"]: r["id"] for r in rows}
        return {requested[u.random_id]: u.id for u in getattr(result, "updates", [])
                if isinstance(u, types.UpdateMessageID) and u.random_id in requested}

    async def forwarded_copies(self, source, target):
        await self.preflight(source, target)
        result = []
        iterator = self.client.iter_messages(self.entities[target.id])
        while True:
            try:
                raw = await self.call(lambda: anext(iterator))
            except StopAsyncIteration:
                return result
            message = normalize(raw, target, target.id in self.no_forward)
            if message.origin and message.origin[0] == source.id and not message.protected:
                result.append(message)

    async def candidates(self, target, topic, baseline):
        # Group history includes all topics. Filtering locally avoids reply-tree pagination ambiguity.
        result = []
        iterator = self.client.iter_messages(self.entities[target.id], min_id=baseline, limit=500)
        while True:
            try:
                raw = await self.call(lambda: anext(iterator))
            except StopAsyncIteration:
                return result
            message = normalize(raw, target, target.id in self.no_forward)
            if message.topic == topic:
                result.append(message)
