import ast
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from telethon import errors, functions, types

from travel_migrator.model import Flood, Message, Rejected, RemovalPermit, fingerprint
from travel_migrator.telegram import Telegram, normalize, peer_of

TIME = datetime(2024, 3, 1, tzinfo=UTC)
PERMITTED_REQUESTS = {
    "GetForumTopicsRequest", "GetForumTopicsByIDRequest", "CreateForumTopicRequest",
    "ForwardMessagesRequest", "GetFullChannelRequest", "DeleteMessagesRequest",
}
PERMITTED_CLIENT_CALLS = {
    "get_dialogs", "get_entity", "get_messages", "iter_messages", "download_media",
}


def telegram_channel(cid, broadcast=False, forum=False, **kwargs):
    return types.Channel(cid, f"Sample {cid}", types.ChatPhotoEmpty(), TIME, broadcast=broadcast,
                         forum=forum, megagroup=forum, access_hash=55, **kwargs)


class ApiStub:
    def __init__(self):
        self.source = telegram_channel(41, broadcast=True)
        self.target = telegram_channel(42, forum=True)
        self.requests = []
        self.media_calls = 0
        self.reply_id = 9

    async def get_entity(self, peer):
        return self.source if peer.channel_id == self.source.id else self.target

    async def download_media(self, *args, **kwargs):
        self.media_calls += 1
        return b"test"

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.messages.ForwardMessagesRequest):
            return SimpleNamespace(updates=[
                types.UpdateMessageID(id=201 + index, random_id=rid)
                for index, rid in enumerate(request.random_id)
            ][::-1])
        if isinstance(request, functions.channels.GetFullChannelRequest):
            return SimpleNamespace(full_chat=SimpleNamespace(participants_count=7))
        if isinstance(request, functions.messages.CreateForumTopicRequest):
            return SimpleNamespace(updates=[types.UpdateMessageID(id=self.reply_id, random_id=request.random_id)])
        return None


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        with patch("travel_migrator.telegram.TelegramClient"):
            self.adapter = Telegram(Path(self.directory.name) / "mock", 123, "0" * 32)
        self.telegram = ApiStub()
        self.adapter.client = self.telegram
        self.source = self.adapter.remember(self.telegram.source)
        self.target = self.adapter.remember(self.telegram.target)

    async def asyncTearDown(self):
        self.directory.cleanup()

    async def test_real_tl_forward_contract_title_and_random_id_mapping(self):
        topic = await self.adapter.create_topic(self.source, self.target, "測試主題", 742)
        rows = [{"id": 11, "random": 844, "topic": topic}, {"id": 12, "random": 855, "topic": topic}]
        self.assertEqual(await self.adapter.forward(self.source, self.target, rows), {11: 201, 12: 202})
        create, forward = self.telegram.requests
        self.assertEqual((create.peer.channel_id, create.title, create.random_id), (42, "測試主題", 742))
        self.assertEqual((forward.to_peer.channel_id, forward.from_peer.channel_id, forward.top_msg_id),
                         (42, 41, topic))
        self.assertEqual(forward.id, [11, 12])
        self.assertEqual(forward.random_id, [844, 855])
        self.assertIsNone(forward.drop_author)
        self.assertIsNone(forward.drop_media_captions)
        self.assertIsNone(forward.allow_paid_stars)
        self.assertTrue(bytes(create))
        self.assertTrue(bytes(forward))

    async def test_delete_tl_request_can_only_target_exact_verified_old_messages(self):
        from unittest.mock import AsyncMock
        self.adapter.account = 99
        self.telegram.target = telegram_channel(42, forum=True, creator=True)
        old, new = Message(31, TIME.isoformat(), topic=9), Message(32, TIME.isoformat(), topic=10)
        permit = RemovalPermit("op", (99, self.source.id, self.target.id), 9, 10, "Old", "New",
                               ((old.id, fingerprint(old), new.id, fingerprint(new)),), "confirmed")
        with patch.object(self.adapter, "topic_info", AsyncMock(return_value={9: ("Old", False), 10: ("New", False)})), patch.object(
                self.adapter, "get", AsyncMock(return_value={31: old, 32: new})):
            with self.assertRaises(ValueError):
                await self.adapter._remove_verified_old(self.source, self.source, permit, lambda _: True)
            with self.assertRaises(ValueError):
                await self.adapter._remove_verified_old(self.source, self.target, permit, lambda _: False)
            from dataclasses import replace
            wrong = replace(permit, entries=((35, fingerprint(old), new.id, fingerprint(new)),))
            with self.assertRaises(ValueError):
                await self.adapter._remove_verified_old(self.source, self.target, wrong, lambda _: True)
            self.assertFalse(self.telegram.requests)
            await self.adapter._remove_verified_old(self.source, self.target, permit, lambda _: True)
        request, = self.telegram.requests
        self.assertIsInstance(request, functions.channels.DeleteMessagesRequest)
        self.assertEqual((request.channel.channel_id, request.id), (42, [31]))

    async def test_live_revalidation_blocks_public_alias_and_protected_source(self):
        self.telegram.target = telegram_channel(42, forum=True, usernames=[types.Username("visible", active=True)])
        with self.assertRaises(ValueError):
            await self.adapter.create_topic(self.source, self.target, "No", 9)
        self.telegram.target = telegram_channel(42, forum=True)
        self.telegram.source = telegram_channel(41, broadcast=True, noforwards=True)
        with self.assertRaisesRegex(Rejected, "CHAT_FORWARDS_RESTRICTED"):
            await self.adapter.forward(self.source, self.target, [{"id": 1, "topic": 2, "random": 3}])
        self.assertEqual(self.telegram.requests, [])

    async def test_raw_document_topic_links_provenance_and_protection(self):
        document = types.Document(1001, 12345, b"sensitive", TIME, "application/pdf", 98, 2,
                                  [types.DocumentAttributeFilename("Osaka.pdf")])
        raw = types.Message(
            id=9, peer_id=types.PeerChannel(42), date=TIME, message="請看連結 #大阪",
            media=types.MessageMediaDocument(document=document),
            entities=[types.MessageEntityTextUrl(2, 2, "https://www.threads.com/@sample/post/123")],
            reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=4, reply_to_top_id=2),
            fwd_from=types.MessageFwdHeader(TIME, from_id=types.PeerChannel(41), channel_post=17),
        )
        actual = normalize(raw, self.target)
        self.assertEqual(actual.media, {"kind": "document", "id": 1001, "mime": "application/pdf",
                                        "name": "Osaka.pdf", "size": 98})
        self.assertEqual(actual.topic, 2)
        self.assertEqual(actual.origin, (self.source.id, 17))
        self.assertTrue(actual.links[0].startswith("https://www.threads"))
        self.assertNotIn("access_hash", actual.media)
        raw.noforwards = True
        protected = normalize(raw, self.target)
        self.assertEqual((protected.text, protected.links, protected.evidence), ("", [], {}))
        with self.assertRaises(ValueError):
            await self.adapter.media_bytes(self.target, raw, protected)
        self.assertEqual(self.telegram.media_calls, 0)

    async def test_member_count_queries_only_confirmed_private_destination(self):
        self.assertEqual(await self.adapter.member_count(self.source, self.target), 7)
        self.assertEqual(self.telegram.requests[-1].channel.channel_id, 42)
        self.telegram.target = telegram_channel(42, forum=True, username="public-fixture")
        with self.assertRaises(ValueError):
            await self.adapter.member_count(self.source, self.target)
        self.assertEqual(len(self.telegram.requests), 1)

    async def test_download_rechecks_channel_protection_after_history_read(self):
        raw = types.Message(9, types.PeerChannel(41), date=TIME, message="sample")
        original = normalize(raw, self.source)
        self.telegram.source = telegram_channel(41, broadcast=True, noforwards=True)
        with self.assertRaisesRegex(ValueError, "受保護"):
            await self.adapter.media_bytes(self.source, raw, original)
        self.assertEqual(self.telegram.media_calls, 0)

    async def test_actual_rpc_error_classes_preserve_safe_semantics(self):
        for code, expected in (
            (errors.ChatForwardsRestrictedError(None), Rejected),
            (errors.ChatAdminRequiredError(None), Rejected),
            (errors.FloodWaitError(None, capture=19), Flood),
            (errors.FloodPremiumWaitError(None, capture=19), Flood),
            (errors.SlowModeWaitError(None, capture=19), Flood),
            (errors.RandomIdDuplicateError(None), errors.RandomIdDuplicateError),
        ):
            async def fail(exc=code):
                raise exc
            with self.assertRaises(expected) as result:
                await self.adapter.call(fail, write=True)
            if isinstance(result.exception, Flood):
                self.assertEqual(result.exception.seconds, 19)

    async def test_forum_peer_must_be_megagroup_and_active_username_public(self):
        self.assertTrue(peer_of(self.telegram.target).forum)
        self.assertFalse(peer_of(telegram_channel(42, forum=False, usernames=[
            types.Username("archived", active=False),
        ])).forum)
        self.assertFalse(peer_of(telegram_channel(42, forum=True, usernames=[
            types.Username("archived", active=False),
        ])).public)


class SourceProtectionAudit(unittest.TestCase):
    def test_static_telegram_call_surface_allowlist(self):
        root = Path(__file__).resolve().parents[1] / "travel_migrator"
        rpc_names = set()
        auth_names = set()
        adapter_calls = set()
        for source in root.glob("*.py"):
            tree = ast.parse(source.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "DeleteMessagesRequest":
                    self.assertEqual(source.name, "telegram.py")
                    owner, = [method.name for method in ast.walk(tree) if isinstance(method, ast.AsyncFunctionDef)
                              and method.lineno <= node.lineno <= method.end_lineno]
                    self.assertEqual(owner, "_remove_verified_old")
                if isinstance(node, ast.Attribute) and node.attr.endswith("Request"):
                    (auth_names if source.name == "login.py" else rpc_names).add(node.attr)
                if (source.name == "telegram.py" and isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Attribute) and node.value.attr == "client"):
                    adapter_calls.add(node.attr)
        self.assertEqual(auth_names, {"SendCodeRequest", "ExportLoginTokenRequest", "ImportLoginTokenRequest"})
        self.assertEqual(rpc_names, PERMITTED_REQUESTS)
        self.assertEqual(adapter_calls, PERMITTED_CLIENT_CALLS)
