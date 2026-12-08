import asyncio
import math
import platform
import re
import sqlite3
import time
from base64 import urlsafe_b64encode
from datetime import UTC, datetime

import telethon
from telethon import errors, events, functions, types, utils

from . import VERSION
from .model import Flood, local_date
from .storage import atomic_json

MIGRATIONS = (errors.PhoneMigrateError, errors.NetworkMigrateError, errors.UserMigrateError)
FLOODS_WITHOUT_DURATION = (errors.PhoneNumberFloodError, errors.PhonePasswordFloodError)
MAX_REDIRECTS = 2
MAX_QR_CODES = 2


class LoginIssue(ValueError):
    def __init__(self, code, text):
        self.code = code
        super().__init__(text)


class LoginDiagnostics:
    def __init__(self, root, method):
        self.path = root / "diagnostics" / "login-latest.json"
        self.data = {
            "版本": VERSION, "Telethon": telethon.__version__, "Python": platform.python_version(),
            "作業系統": platform.system(), "模式": method,
            "時間": local_date(datetime.now(UTC).isoformat()), "原有 Session": None, "步驟": [],
        }
        self.stage = "輸入檢查"

    def record(self, stage, event, **facts):
        self.stage = stage
        self.data["步驟"].append({"階段": stage, "事件": event, **facts})

    def finish(self, code):
        self.data["結果"] = code
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(self.path, self.data)


def problem(exc):
    if isinstance(exc, LoginIssue):
        return exc
    known = {
        errors.ApiIdInvalidError: ("API_ID_INVALID", "Telegram 拒絕 API ID 或 API Hash，請核對應用程式設定。"),
        errors.PhoneNumberInvalidError: ("PHONE_NUMBER_INVALID", "手機號碼無效，請輸入含國碼的號碼。"),
        errors.PhoneNumberBannedError: ("PHONE_NUMBER_BANNED", "Telegram 拒絕此手機號碼登入。"),
        errors.PhoneNumberUnoccupiedError: ("ACCOUNT_NOT_FOUND", "請先在官方 Telegram App 註冊帳號。"),
        errors.PhoneCodeExpiredError: ("PHONE_CODE_EXPIRED", "驗證碼已過期，請手動重新開始登入。"),
        errors.AuthKeyDuplicatedError: ("AUTH_KEY_DUPLICATED", "Session 金鑰被 Telegram 拒絕。請使用新的本機設定檔名稱登入。"),
        errors.AuthRestartError: ("AUTH_RESTART", "Telegram 要求重啟登入，請稍候後手動重試。"),
        errors.AuthTokenExpiredError: ("QR_EXPIRED", "QR Code 已過期，請手動重新開始掃碼登入。"),
        errors.AuthTokenInvalidError: ("QR_INVALID", "QR Code 已無效，請使用目前視窗產生的 QR Code。"),
    }
    if type(exc) in known:
        return LoginIssue(*known[type(exc)])
    if isinstance(exc, sqlite3.Error):
        return LoginIssue("LOCAL_SQLITE", "無法開啟本機 Session 或資料庫。請檢查檔案及權限，或用新的本機設定檔登入。")
    if isinstance(exc, (TimeoutError, errors.TimedOutError)):
        return LoginIssue("TIMEOUT", "Telegram 回應逾時。請確認網路後手動重試。")
    if isinstance(exc, OSError):
        return LoginIssue("CONNECTION_OR_IO", "連線或本機讀寫失敗。請確認網路與程式資料夾權限。")
    if isinstance(exc, errors.RPCError):
        return LoginIssue("TELEGRAM_RPC", "Telegram 拒絕登入請求。請確認登入方式及帳號狀態。")
    return LoginIssue("LOGIN_ERROR", "登入未完成。請查看本機登入診斷。")


class Login:
    def __init__(self, api, store, control, diagnostics):
        self.api, self.client, self.store = api, api.client, store
        self.control, self.report = control, diagnostics
        self.redirects = 0
        self.authenticated = False

    def dc(self):
        dc = self.client.session.dc_id
        return dc if isinstance(dc, int) and 0 < dc < 1000 else None

    async def step(self, stage, operation):
        visited = set()
        while True:
            await self.control.checkpoint()
            before = self.dc()
            visited.add(before)
            self.report.record(stage, "開始", DC=before)
            try:
                result = await self.api.call(operation)
                self.report.record(stage, "完成", DC=self.dc())
                return result
            except MIGRATIONS as exc:
                target = exc.new_dc
                self.report.record(stage, type(exc).__name__, 原DC=before, 目前DC=self.dc(), 目標DC=target)
                if self.authenticated and not isinstance(exc, errors.UserMigrateError):
                    raise LoginIssue("AUTHORIZED_REDIRECT", "Telegram 現有 Session 的登入位置有衝突。請保留舊設定檔並使用新設定檔登入。") from None
                if not isinstance(target, int) or not 0 < target < 1000 or target in visited:
                    raise LoginIssue("DC_REDIRECT_LOOP", "Telegram 資料中心切換無法完成。請稍候後重試。") from None
                await self.move(stage, target)
            except (Flood, *FLOODS_WITHOUT_DURATION) as exc:
                raise self.cooldown(stage, exc) from None

    def cooldown(self, stage, exc):
        seconds = max(1, exc.seconds) if isinstance(exc, Flood) else 900
        self.store.flood(0, seconds)
        detail = "Telegram 要求等待" if isinstance(exc, Flood) else "Telegram 限制登入，本機暫停"
        self.report.record(stage, "登入限流", 等待秒數=seconds)
        return LoginIssue("FLOOD_WAIT", f"{detail} {seconds} 秒再試。")

    async def move(self, stage, target):
        self.redirects += 1
        if self.redirects > MAX_REDIRECTS:
            raise LoginIssue("DC_REDIRECT_LIMIT", "已達本次登入的資料中心切換上限。")
        if self.dc() == target:
            return  # Telethon already switched but used its single request attempt.
        try:
            await self.api.call(lambda: self.client._switch_dc(target))
        except (Flood, *FLOODS_WITHOUT_DURATION) as exc:
            raise self.cooldown(stage, exc) from None

    async def authorize(self, method, phone, ask_code, ask_password, show_qr, close_qr):
        await self.step("連線", self.client.connect)
        user = await self.step("檢查 Session", self.client.get_me)
        if user:
            self.authenticated = True
            self.report.record("檢查 Session", "沿用有效 Session", DC=self.dc())
            return user
        self.report.record("檢查 Session", "需要登入", DC=self.dc())
        try:
            if method == "qr":
                return await self.qr(show_qr, close_qr)
            return await self.phone(phone, ask_code)
        except errors.SessionPasswordNeededError:
            close_qr()
            for _ in range(3):
                password = await ask_password()
                if not password:
                    raise LoginIssue("PASSWORD_EMPTY", "請輸入 Telegram 兩步驟驗證密碼。") from None
                try:
                    return await self.step("兩步驟驗證", lambda value=password: self.client.sign_in(password=value))
                except errors.PasswordHashInvalidError:
                    self.report.record("兩步驟驗證", "密碼不符")
            raise LoginIssue("PASSWORD_INVALID", "兩步驟驗證密碼錯誤，已用完本次輸入次數。") from None

    async def phone(self, phone, ask_code):
        if not re.fullmatch(r"\+[0-9]{7,15}", phone):
            raise LoginIssue("PHONE_FORMAT", "請輸入含國碼的手機號碼，或選擇 QR Code 登入。")
        number = utils.parse_phone(phone)
        result = await self.step("要求驗證碼", lambda: self.client(functions.auth.SendCodeRequest(
            number, self.client.api_id, self.client.api_hash, types.CodeSettings(),
        )))
        if isinstance(result, types.auth.SentCodeSuccess):
            return await self.complete(result.authorization)
        if not isinstance(result, types.auth.SentCode) or not result.phone_code_hash:
            raise LoginIssue("CODE_UNAVAILABLE", "Telegram 未提供可用的驗證碼流程，請改用 QR Code。")
        for _ in range(3):
            code = (await ask_code()).strip()
            if re.fullmatch(r"[0-9]{3,10}", code):
                try:
                    return await self.step("提交驗證碼", lambda value=code: self.client.sign_in(
                        number, value, phone_code_hash=result.phone_code_hash,
                    ))
                except errors.PhoneCodeInvalidError:
                    self.report.record("提交驗證碼", "驗證碼不符")
            else:
                self.report.record("提交驗證碼", "格式不符")
        raise LoginIssue("CODE_INVALID", "驗證碼無效，已用完本次輸入次數。")

    async def complete(self, authorization):
        if not isinstance(authorization, types.auth.Authorization):
            raise LoginIssue("ACCOUNT_NOT_FOUND", "請先在官方 Telegram App 註冊帳號。")
        self.authenticated = True
        return await self.step("初始化 Session", lambda: self.client._on_login(authorization.user))

    async def qr(self, show, close):
        event = asyncio.Event()

        async def accepted(_):
            event.set()

        async def enable():
            try:
                await self.client.set_receive_updates(True)
            except errors.UnauthorizedError:
                # The update setting is applied locally before the unauthenticated state request.
                pass

        def export():
            return self.client(functions.auth.ExportLoginTokenRequest(self.client.api_id, self.client.api_hash, []))

        self.client.add_event_handler(accepted, events.Raw(types.UpdateLoginToken))
        try:
            await self.step("啟用登入更新", enable)
            for _ in range(MAX_QR_CODES):
                event.clear()
                token = await self.step("取得 QR Code", export)
                if isinstance(token, types.auth.LoginToken):
                    seconds = max(0, min(120, (token.expires - datetime.now(UTC)).total_seconds()))
                    if not seconds:
                        continue
                    url = "tg://login?token=" + urlsafe_b64encode(token.token).decode("ascii").rstrip("=")
                    show(url, math.ceil(seconds))
                    if not await self.wait_scan(event, seconds):
                        close()
                        self.report.record("掃碼", "QR Code 到期")
                        continue
                    close()
                    token = await self.step("確認掃碼", export)
                if isinstance(token, types.auth.LoginTokenMigrateTo):
                    self.report.record("確認掃碼", "QR 資料中心遷移", 原DC=self.dc(), 目標DC=token.dc_id)
                    await self.move("確認掃碼", token.dc_id)
                    token = await self.step("匯入 QR 登入", lambda value=token.token: self.client(
                        functions.auth.ImportLoginTokenRequest(value),
                    ))
                if isinstance(token, types.auth.LoginTokenSuccess):
                    return await self.complete(token.authorization)
            raise LoginIssue("QR_EXPIRED", "本次 QR Code 已過期或尚未確認，請手動重新開始。")
        finally:
            close()
            self.client.remove_event_handler(accepted)
            await self.client.set_receive_updates(False)

    async def wait_scan(self, event, seconds):
        end = time.monotonic() + seconds
        while (remaining := end - time.monotonic()) > 0:
            await self.control.checkpoint()
            try:
                await asyncio.wait_for(event.wait(), timeout=min(0.15, remaining))
            except TimeoutError:
                continue
            return True
        return False
