"""MFA pending 生命周期：页面 token、CSRF、错误/重发上限与验证码提交。"""

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any, Protocol

import httpx

from app.integrations.ntu.cas import MfaPage
from app.integrations.ntu.errors import NtuError, NtuMfaTrustedError

logger = logging.getLogger(__name__)

CODE_TTL = 300.0
PENDING_TTL = 5400.0
RESEND_COOLDOWN = 120.0
MAX_ATTEMPTS = 5
MAX_RESENDS = 3


class MfaClient(Protocol):
    """MfaService 依赖的客户端接口（NtuPaymentClient 实现）。"""

    @property
    def mfa_page(self) -> MfaPage | None: ...

    @property
    def mfa_pending(self) -> dict[str, object] | None: ...

    async def send_mfa_sms(self) -> dict[str, Any]: ...

    async def submit_mfa_code(self, code: str) -> dict[str, Any]: ...

    def set_mfa_pending(self, pending: dict[str, object] | None) -> None: ...


class MfaError(Exception):
    """MFA 流程错误（发码失败、无待验证会话等）。"""


@dataclass
class MfaPending:
    """待验证状态；token 与 CSRF 只存哈希，原始值仅出现在 URL/页面。"""

    token_hash: str
    csrf_hash: str
    created_at: float
    last_sent_at: float
    code_sent_at: float
    attempts: int
    resends: int
    service: str

    @property
    def code_expires_at(self) -> float:
        return self.code_sent_at + CODE_TTL

    @property
    def expires_at(self) -> float:
        return self.created_at + PENDING_TTL

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "MfaPending":
        return cls(
            token_hash=str(raw["token_hash"]),
            csrf_hash=str(raw["csrf_hash"]),
            created_at=float(raw["created_at"]),
            last_sent_at=float(raw["last_sent_at"]),
            code_sent_at=float(raw["code_sent_at"]),
            attempts=int(raw["attempts"]),
            resends=int(raw["resends"]),
            service=str(raw["service"]),
        )


@dataclass(frozen=True)
class MfaResult:
    """页面提交结果；status 为 HTTP 状态码。"""

    ok: bool
    message: str
    status: int = 200


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _sms_sent(result: dict[str, Any]) -> bool:
    return result.get("res") == "success"


def _session_invalid(result: dict[str, Any]) -> bool:
    """学校返回 success=false 或 errCode：MFA 会话已失效，需要重新登录。"""
    return result.get("success") is False or bool(result.get("errCode"))


class MfaService:
    """单实例 pending 管理；持久化经 NtuPaymentClient 的 session.json。"""

    def __init__(self, client: MfaClient):
        self._client = client
        self._pending: MfaPending | None = None
        self._token: str | None = None
        self._lock = asyncio.Lock()
        raw = client.mfa_pending
        if isinstance(raw, dict):
            try:
                self._pending = MfaPending.from_dict(raw)
            except (KeyError, TypeError, ValueError):
                logger.warning("多因子认证：待验证状态不可解析，已忽略")
                self._pending = None
            else:
                logger.info("多因子认证：待验证状态已从会话文件恢复")

    def current(self) -> MfaPending | None:
        """当前有效 pending；过期即清除。"""
        if self._pending is None:
            return None
        if time.time() >= self._pending.expires_at:
            logger.info("多因子认证：待验证状态已过期")
            self.clear()
            return None
        return self._pending

    async def start(self) -> str:
        """MFA 刚被触发：发送验证码并建立 pending，返回页面 token。"""
        async with self._lock:
            page = self._client.mfa_page
            if page is None:
                raise MfaError("当前没有待完成的多因子认证会话")
            try:
                result = await self._client.send_mfa_sms()
            except (NtuError, httpx.HTTPError, ValueError) as e:
                raise MfaError(str(e)) from e
            if not _sms_sent(result):
                raise MfaError(str(result.get("returnMessage") or "验证码发送失败"))
            token = secrets.token_urlsafe(32)
            self._token = token
            now = time.time()
            self._pending = MfaPending(
                token_hash=_hash(token),
                csrf_hash="",
                created_at=now,
                last_sent_at=now,
                code_sent_at=now,
                attempts=0,
                resends=0,
                service=page.service,
            )
            self._save()
            logger.info("多因子认证：验证码已发送，待验证状态已建立")
            return token

    def get(self, token: str) -> MfaPending | None:
        """按原始 token 查找 pending；不匹配返回 None。"""
        pending = self.current()
        if pending is None:
            return None
        if not hmac.compare_digest(pending.token_hash, _hash(token)):
            return None
        return pending

    def new_csrf(self, token: str) -> str | None:
        """为页面渲染生成新 CSRF；旧值立即失效。"""
        pending = self.get(token)
        if pending is None:
            return None
        csrf = secrets.token_urlsafe(32)
        pending.csrf_hash = _hash(csrf)
        self._save()
        return csrf

    def code_expired(self, pending: MfaPending) -> bool:
        return time.time() >= pending.code_expires_at

    def verify_csrf(self, token: str, csrf: str) -> bool:
        pending = self.get(token)
        if pending is None or not pending.csrf_hash:
            return False
        return hmac.compare_digest(pending.csrf_hash, _hash(csrf))

    async def auto_resend(self) -> str | None:
        """轮询兜底：验证码过期且未达重发上限时自动重发；返回页面 token。

        容器重启后原始 token 不在内存：此时生成新 token 并更新哈希，
        旧链接失效，卡片与短信使用新链接。
        """
        async with self._lock:
            pending = self.current()
            if pending is None or not self.code_expired(pending):
                return None
            if pending.resends >= MAX_RESENDS:
                logger.warning("多因子认证：重发次数已达上限，待验证状态已作废")
                self.clear()
                return None
            if self._client.mfa_page is None:
                logger.warning("多因子认证：会话不可用，待验证状态已作废")
                self.clear()
                return None
            try:
                result = await self._client.send_mfa_sms()
            except (NtuError, httpx.HTTPError, ValueError) as e:
                logger.warning("多因子认证自动重发失败：%s", e)
                return None
            if not _sms_sent(result):
                if _session_invalid(result):
                    logger.warning("多因子认证：会话已失效，待验证状态已作废")
                    self.clear()
                return None
            now = time.time()
            pending.last_sent_at = now
            pending.code_sent_at = now
            pending.resends += 1
            if self._token is None:
                self._token = secrets.token_urlsafe(32)
                pending.token_hash = _hash(self._token)
                pending.csrf_hash = ""
            self._save()
            logger.info("多因子认证：验证码已自动重发（第 %d 次）", pending.resends)
            return self._token

    async def resend(self, token: str) -> MfaPending | None:
        """手动重发验证码；受 120 秒冷却与 3 次上限约束。"""
        async with self._lock:
            pending = self.get(token)
            if pending is None:
                return None
            now = time.time()
            if now - pending.last_sent_at < RESEND_COOLDOWN:
                return None
            if pending.resends >= MAX_RESENDS:
                logger.warning("多因子认证：重发次数已达上限，待验证状态已作废")
                self.clear()
                return None
            if self._client.mfa_page is None:
                logger.warning("多因子认证：会话不可用，待验证状态已作废")
                self.clear()
                return None
            try:
                result = await self._client.send_mfa_sms()
            except (NtuError, httpx.HTTPError, ValueError) as e:
                logger.warning("多因子认证手动重发失败：%s", e)
                return None
            if not _sms_sent(result):
                if _session_invalid(result):
                    logger.warning("多因子认证：会话已失效，待验证状态已作废")
                    self.clear()
                return None
            pending.last_sent_at = now
            pending.code_sent_at = now
            pending.resends += 1
            self._save()
            logger.info("多因子认证：验证码已手动重发（第 %d 次）", pending.resends)
            return pending

    async def submit(self, token: str, code: str, csrf: str) -> MfaResult:
        """校验 CSRF、错误次数与验证码有效期后提交学校接口。"""
        async with self._lock:
            pending = self.get(token)
            if pending is None:
                return MfaResult(False, "链接已失效，请等待新的验证信息", 404)
            if not self.verify_csrf(token, csrf):
                logger.warning("多因子认证：页面校验失败")
                return MfaResult(False, "页面已失效，请刷新后重试", 403)
            if not (code.isascii() and code.isdigit()):
                return MfaResult(False, "请输入数字验证码", 400)
            if pending.attempts >= MAX_ATTEMPTS:
                logger.warning("多因子认证：尝试次数过多，待验证状态已作废")
                self.clear()
                return MfaResult(False, "尝试次数过多，请等待新的验证信息", 429)
            if self.code_expired(pending):
                logger.info("多因子认证：验证码已过期，未提交学校")
                return MfaResult(False, "验证码已过期，请重新发送", 410)
            if self._client.mfa_page is None:
                logger.warning("多因子认证：会话已失效，待验证状态已作废")
                self.clear()
                return MfaResult(False, "认证会话已失效，请等待新的验证信息", 410)
            try:
                result = await self._client.submit_mfa_code(code)
            except NtuMfaTrustedError:
                logger.info("多因子认证：验证通过，业务会话未建立，待验证状态已清理")
                self.clear()
                return MfaResult(True, "验证成功")
            except (NtuError, httpx.HTTPError, ValueError) as e:
                logger.warning("多因子认证验证码提交失败：%s", e)
                return MfaResult(False, "验证失败，请稍后重试", 502)
            if result.get("code") == "reAuth_success":
                self.clear()
                return MfaResult(True, "验证成功")
            if result.get("code") in ("reAuth_failed", "reAuth_unauthorized"):
                pending.attempts += 1
                self._save()
                logger.warning("多因子认证：验证码错误（第 %d 次）", pending.attempts)
                return MfaResult(False, "验证码错误或已过期", 400)
            logger.warning("多因子认证：认证会话已失效，待验证状态已作废")
            self.clear()
            return MfaResult(False, "认证会话已失效，请等待新的验证信息", 410)

    def clear(self) -> None:
        self._pending = None
        self._token = None
        self._client.set_mfa_pending(None)

    def _save(self) -> None:
        if self._pending is None:
            self._client.set_mfa_pending(None)
            return
        self._client.set_mfa_pending(self._pending.to_dict())
