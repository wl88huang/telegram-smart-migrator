import asyncio
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from telethon import errors, functions, types

from travel_migrator.engine import Cancelled, Control
from travel_migrator.login import Login, LoginDiagnostics, LoginIssue
from travel_migrator.model import Flood
from travel_migrator.store import Store

USER = types.User(id=17, first_name="Fixture")
CODE = types.auth.SentCode(types.auth.SentCodeTypeApp(5), "fixture-code-hash")
TOKEN = types.auth.LoginToken(datetime.now(UTC) + timedelta(minutes=10), b"fixture-token")


class FakeAuth:
    def __init__(self):
        self.client = self
        self.session = SimpleNamespace(dc_id=2)
        self.api_id, self.api_hash = 123, "fixture-api-hash"
        self.requests = []
        self.replies = []
        self.manual_switches = []
        self.sign_ins = []
        self.answers = []
        self.updates = []
        self.handlers = []
        self.user = None

    async def call(self, action):
        return await action()

    async def connect(self):
        pass

    async def get_me(self):
        return self.user

    async def _switch_dc(self, target):
        self.manual_switches.append(target)
        self.session.dc_id = target

    async def _on_login(self, user):
        self.user = user
        return user

    async def __call__(self, request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, tuple):
            self.session.dc_id, reply = reply
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        self.sign_ins.append((phone, code, phone_code_hash, password))
        answer = self.answers.pop(0) if self.answers else USER
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def set_receive_updates(self, enabled):
        self.updates.append(enabled)
        if enabled:
            raise errors.AuthKeyUnregisteredError(None)

    def add_event_handler(self, callback, event):
        self.handlers.append(callback)

    def remove_event_handler(self, callback):
        self.handlers.remove(callback)


class LoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = Store(root / "mock.sqlite")
        self.addCleanup(self.store.db.close)
        self.client = FakeAuth()
        self.ctl = Control()
        self.report = LoginDiagnostics(root, "test")
        self.login = Login(self.client, self.store, self.ctl, self.report)
        self.codes = ["12345"]
        self.passwords = ["fixture-local-password"]
        self.shown = []

    async def authorize(self, method="phone"):
        async def code():
            return self.codes.pop(0)

        async def password():
            return self.passwords.pop(0)

        def show(url, seconds):
            self.shown.append((url, seconds))
            asyncio.create_task(self.client.handlers[0](types.UpdateLoginToken()))

        return await self.login.authorize(method, "+12025550123", code, password, show, lambda: None)

    async def test_phone_reissues_once_after_telethon_switched_without_double_switch(self):
        self.client.replies = [(4, errors.PhoneMigrateError(None, capture=4)), CODE]
        self.assertIs(await self.authorize(), USER)
        self.assertEqual(len(self.client.requests), 2)
        self.assertFalse(self.client.manual_switches)
        self.assertIsInstance(self.client.requests[-1], functions.auth.SendCodeRequest)

    async def test_network_and_user_migration_use_bounded_switches(self):
        self.client.replies = [errors.NetworkMigrateError(None, capture=1),
                               errors.UserMigrateError(None, capture=3), CODE]
        self.assertIs(await self.authorize(), USER)
        self.assertEqual(self.client.manual_switches, [1, 3])

    async def test_migration_cycle_stops_before_another_retry(self):
        self.client.replies = [errors.PhoneMigrateError(None, capture=4), errors.NetworkMigrateError(None, capture=2)]
        with self.assertRaises(LoginIssue) as issue:
            await self.authorize()
        self.assertEqual(issue.exception.code, "DC_REDIRECT_LOOP")
        self.assertEqual(len(self.client.requests), 2)

    async def test_existing_session_reused_without_requesting_code_or_token(self):
        self.client.user = USER
        self.assertIs(await self.authorize("qr"), USER)
        self.assertFalse(self.client.requests)
        self.assertFalse(self.client.updates)

    async def test_first_login_with_invalid_code_and_2fa_does_not_resend_code(self):
        self.client.replies = [CODE]
        self.codes = ["11111", "12345"]
        self.passwords = ["bad", "fixture-local-password"]
        self.client.answers = [errors.PhoneCodeInvalidError(None), errors.SessionPasswordNeededError(None),
                               errors.PasswordHashInvalidError(None), USER]
        self.assertIs(await self.authorize(), USER)
        self.assertEqual(len(self.client.requests), 1)
        self.assertEqual(len(self.client.sign_ins), 4)

    async def test_expired_code_stops_no_automatic_resend(self):
        self.client.replies = [CODE]
        self.client.answers = [errors.PhoneCodeExpiredError(None)]
        with self.assertRaises(errors.PhoneCodeExpiredError):
            await self.authorize()
        self.assertEqual(len(self.client.requests), 1)

    async def test_qr_uses_migrate_token_and_releases_updates(self):
        self.client.replies = [TOKEN, types.auth.LoginTokenMigrateTo(3, b"import-fixture"),
                               types.auth.LoginTokenSuccess(types.auth.Authorization(USER))]
        self.assertIs(await self.authorize("qr"), USER)
        self.assertEqual(self.client.manual_switches, [3])
        self.assertTrue(self.shown[0][0].startswith("tg://login?token="))
        self.assertIsInstance(self.client.requests[-1], functions.auth.ImportLoginTokenRequest)
        self.assertEqual(self.client.updates, [True, False])
        self.assertFalse(self.client.handlers)

    async def test_qr_two_factor_and_no_phone(self):
        self.client.replies = [TOKEN, errors.SessionPasswordNeededError(None)]
        self.assertIs(await self.authorize("qr"), USER)
        self.assertEqual(self.client.sign_ins, [(None, None, None, "fixture-local-password")])
        self.assertTrue(all(isinstance(r, functions.auth.ExportLoginTokenRequest) for r in self.client.requests))

    async def test_qr_expiration_has_bounded_refresh(self):
        expired = types.auth.LoginToken(datetime.now(UTC) - timedelta(seconds=1), b"expired-fixture")
        self.client.replies = [expired, expired]
        with self.assertRaises(LoginIssue) as issue:
            await self.authorize("qr")
        self.assertEqual(issue.exception.code, "QR_EXPIRED")
        self.assertEqual(len(self.client.requests), 2)
        self.assertFalse(self.client.handlers)

    async def test_qr_cancel_cleans_update_subscription(self):
        self.client.replies = [TOKEN]
        def cancel(*_):
            self.ctl.cancelled = True
        with self.assertRaises(Cancelled):
            await self.login.authorize("qr", "", None, None, cancel, lambda: None)
        self.assertEqual(self.client.updates, [True, False])
        self.assertFalse(self.client.handlers)

    async def test_flood_wait_persisted_and_diagnostics_exclude_secrets(self):
        self.client.replies = [CODE]
        self.client.answers = [errors.SessionPasswordNeededError(None), Flood(32)]
        with self.assertRaises(LoginIssue) as issue:
            await self.authorize()
        self.assertEqual(issue.exception.code, "FLOOD_WAIT")
        self.assertGreater(self.store.wait_until(0), 0)
        self.report.finish(issue.exception.code)
        text = self.report.path.read_text(encoding="utf-8")
        for secret in ("+12025550123", "12345", "fixture-token", "fixture-api-hash",
                       "fixture-code-hash", "fixture-local-password"):
            self.assertNotIn(secret, text)
        self.assertIn("32", text)
        self.assertIn("兩步驟驗證", text)
