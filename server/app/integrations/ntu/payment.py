"""MNetWorkUI 电费查询客户端。

核心纪律：最小化完整登录次数——学校后台会记录登录事件，
轻续期（零登录记录）优先，完整登录仅在 CASTGC 失效时发生并强制节流。
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar, cast

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential
from tenacity.wait import wait_base

from app.config import Settings

from . import cas
from .errors import (
    NtuAuthError,
    NtuCaptchaRequiredError,
    NtuCheckoutError,
    NtuContractError,
    NtuMfaRequiredError,
    NtuMfaTrustedError,
    NtuNetworkError,
    NtuQueryError,
    NtuSessionError,
    NtuSessionExpiredError,
)
from .schemas import RoomRef

# ---- 学校端点与常量----
CAS_LOGIN_PATH = "/authserver/login"
CAS_LOGOUT_PATH = "/authserver/logout"
CAS_NEED_CAPTCHA_PATH = "/authserver/checkNeedCaptcha.htl"
CAS_BFP_PATH = "/authserver/bfp/info"
CAS_REAUTH_PAGE = "reAuthLoginView.do"
CAS_CHANGE_REAUTH_PATH = "/authserver/reAuthCheck/changeReAuthType.do"
CAS_DYNAMIC_CODE_PATH = "/authserver/dynamicCode/getDynamicCodeByReauth.do"
CAS_REAUTH_SUBMIT_PATH = "/authserver/reAuthCheck/reAuthSubmit.do"
MNET_SERVICE_URL = (
    "http://pay.ntu.edu.cn/MNetWorkUI/signAuthentication?url=publicPayPro!openUserPayProList.do"
)
MNET_QUERY_PATH = "/MNetWorkUI/elecManage!querySydl10304.do"
FACTORY_CODE = "E017"  # 电费项目厂商码（项目页路径 elecdetails5118E017）
# 校区 id → sign 拼音；不在表内的 xiaoqu_id = 契约失败
CAMPUS_SIGNS = {1: "qidong", 2: "zhuxiaoqu", 4: "qixiu"}

DESKTOP_UA = "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0"

_CASTGC_DOMAIN = "authserver.ntu.edu.cn"
_PAY_DOMAIN = "pay.ntu.edu.cn"
FINGERPRINT_COOKIE = "MULTIFACTOR_BROWSER_FINGERPRINT"
_MFA_ORIGIN = "https://authserver.ntu.edu.cn"
_MFA_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Referer": _MFA_ORIGIN + "/authserver/reAuthCheck/reAuthLoginView.do",
    "Origin": _MFA_ORIGIN,
}

_DEFAULT_RETRY_WAIT = wait_exponential(multiplier=1, min=1, max=8)

# 可重试异常族：平台业务失败与网络层失败（幂等廉价的查询操作按主流做法统一有界重试）
_RETRYABLE = (NtuQueryError, NtuNetworkError)

_T = TypeVar("_T")

logger = logging.getLogger(__name__)


class BalanceClient(Protocol):
    """NTU 客户端抽象（轮询器依赖此协议，测试可用替身实现）。"""

    async def get_balance(self, room: RoomRef) -> float: ...


class NtuPaymentClient:
    """登录态生命周期 + 电费查询。单实例贯穿应用生命周期（cookie jar 常驻内存）。"""

    def __init__(
        self,
        http: httpx.AsyncClient,
        settings: Settings,
        min_login_interval: float = 600.0,
        retry_attempts: int = 3,
        retry_wait: wait_base = _DEFAULT_RETRY_WAIT,
        session_path: Path | None = None,
    ):
        self._http = http
        self._settings = settings
        self._min_login_interval = min_login_interval
        self._retry_attempts = retry_attempts
        self._retry_wait = retry_wait
        self._last_full_login = float("-inf")
        self._session_path = session_path
        self._mfa_page: cas.MfaPage | None = None
        self._mfa_pending: dict[str, object] | None = None
        if session_path is not None:
            self._load_session()
        self._apply_fingerprint()

    def _apply_fingerprint(self) -> None:
        """写入部署密钥中的指纹，覆盖会话文件可能残留的旧值。"""
        self._http.cookies.set(
            FINGERPRINT_COOKIE,
            self._settings.cas_browser_fingerprint.strip(),
            domain=_CASTGC_DOMAIN,
            path="/",
        )

    # ---- 对外入口（统一会话自愈 + 网络层异常翻译）----

    async def get_balance(self, room: RoomRef) -> float:
        """查询房间余额（度）。会话过期时自愈一次（轻续期→完整登录）后重试一次。"""

        async def op() -> float:
            result = await self._post_json(
                MNET_QUERY_PATH,
                {
                    "room_id": room.room_id,
                    "loudong_id": room.loudong_id,
                    "xiaoqu_id": room.xiaoqu_id,
                    "factorycode": FACTORY_CODE,
                    "sign": CAMPUS_SIGNS[room.xiaoqu_id],
                },
            )
            return float(result["balance"])

        return await self._with_session(lambda: self._with_retry(op))

    # ---- 平台 API 统一契约----

    async def _post_json(self, path: str, data: dict[str, object]) -> dict[str, Any]:
        """POST 平台接口并执行统一响应契约。"""
        resp = await self._http.post(self._pay_url(path), data=data)
        if resp.is_redirect:  # 302 的 Location 是状态分类点
            location = resp.headers.get("location", "")
            if "slogin.html" in location:
                raise NtuSessionExpiredError("请求被重定向到登录页")
            if "/pages/error/accounting.jsp" in location:
                raise NtuCheckoutError("学校系统结账期")
            raise NtuContractError(f"异常重定向: {location}", "重定向去向")
        if resp.status_code != 200:
            raise NtuQueryError(f"HTTP {resp.status_code}")

        try:
            result = resp.json()
        except ValueError:
            raise NtuContractError("响应非 JSON", "查询响应字段") from None

        if result["returncode"] != "SUCCESS":
            raise NtuQueryError(f"查询失败: {result['returnmsg']}")
        return result

    async def _with_session(self, op: Callable[[], Awaitable[_T]]) -> _T:
        """会话过期自愈一次后重试一次；网络层失败统一翻译为 NtuNetworkError。"""
        try:
            try:
                return await op()
            except NtuSessionExpiredError:
                await self._restore_session()
                try:
                    return await op()
                except NtuSessionExpiredError as e:
                    raise NtuSessionError("续期后查询仍被拒，等下个调度周期") from e
        except httpx.HTTPError as e:
            raise NtuNetworkError("学校服务器网络异常") from e

    async def _with_retry(self, op: Callable[[], Awaitable[_T]]) -> _T:
        """tenacity 有界重试：指数退避（业界标准重试库，可重试族 = 业务失败 + 网络失败）。"""
        return await AsyncRetrying(
            retry=retry_if_exception_type(_RETRYABLE),
            stop=stop_after_attempt(self._retry_attempts),
            wait=self._retry_wait,
            reraise=True,
        )(op)

    # ---- 会话恢复----

    # ---- 会话持久化（部署/重启后免完整登录，延续登录次数纪律）----

    def _load_session(self) -> None:
        """从磁盘恢复 cookie jar、MFA 页参数与 pending；文件缺失/损坏/全过期 = 静默跳过。"""
        if self._session_path is None:
            return
        try:
            raw: object = json.loads(self._session_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            logger.warning("会话文件不可读，走完整登录：%s", e)
            return
        cookies: list[object]
        if isinstance(raw, dict):
            data = cast("dict[str, object]", raw)
            cookies_raw = data.get("cookies", [])
            cookies = cast("list[object]", cookies_raw) if isinstance(cookies_raw, list) else []
            pending = data.get("mfa_pending")
            if isinstance(pending, dict):
                self._mfa_pending = cast("dict[str, object]", pending)
            page = data.get("mfa_page")
            if isinstance(page, dict):
                try:
                    self._mfa_page = cas.MfaPage.from_dict(cast("dict[str, object]", page))
                except ValueError as e:
                    logger.warning("多因子认证页参数不可解析，已忽略：%s", e)
                    self._mfa_page = None
        else:
            cookies = cast("list[object]", raw) if isinstance(raw, list) else []
        now = time.time()
        restored = 0
        for item in cookies:
            if not isinstance(item, dict):
                continue
            c = cast("dict[str, object]", item)
            value = c.get("value")
            name = c.get("name")
            if value is None or not isinstance(name, str):
                continue
            expires = c.get("expires")
            if isinstance(expires, (int, float)) and expires < now:
                continue
            self._http.cookies.set(
                name,
                str(value),
                domain=str(c.get("domain") or ""),
                path=str(c.get("path") or "/"),
            )
            restored += 1
        if restored:
            logger.info("从磁盘恢复 %d 个会话 cookie", restored)

    def _save_session(self) -> None:
        """原子落盘 cookies 与 MFA pending（.part → rename，权限 600）。"""
        if self._session_path is None:
            return
        cookies = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "expires": c.expires,
            }
            for c in self._http.cookies.jar
            if c.value is not None
        ]
        payload = json.dumps(
            {
                "cookies": cookies,
                "mfa_pending": self._mfa_pending,
                "mfa_page": self._mfa_page.to_dict() if self._mfa_page is not None else None,
            },
            ensure_ascii=False,
        )
        try:
            self._session_path.parent.mkdir(parents=True, exist_ok=True)
            part = self._session_path.with_suffix(".part")
            part.write_text(payload, encoding="utf-8")
            part.replace(self._session_path)
            self._session_path.chmod(0o600)
        except OSError as e:
            logger.warning("会话持久化失败，下次将执行完整登录：%s", e)

    async def _restore_session(self) -> None:
        logger.info("业务会话过期，触发自愈")
        if self._has_castgc() and await self._light_renew():
            self._save_session()
            return
        await self._full_login()

    async def _light_renew(self) -> bool:
        """CASTGC 有效时重走 SSO 跳转链换新 JSESSIONID——无凭据提交，零登录记录。"""
        resp = await self._http.get(
            self._cas_url(CAS_LOGIN_PATH),
            params={"service": MNET_SERVICE_URL},
            follow_redirects=True,
        )
        ticket_seen = any("ticket=" in str(h.url) for h in resp.history)
        renewed = (
            ticket_seen and resp.url.host == _PAY_DOMAIN and "slogin.html" not in str(resp.url)
        )
        logger.info("轻续期%s", "成功" if renewed else "未取得业务会话")
        return renewed

    async def _full_login(self) -> None:
        since = time.monotonic() - self._last_full_login
        if since < self._min_login_interval:
            logger.warning("完整登录节流中（距上次登录 %d 秒）", int(since))
            raise NtuSessionError(f"完整登录节流中（距上次登录 {int(since)} 秒）")
        self._last_full_login = time.monotonic()

        if self._has_castgc():
            await self._http.get(self._cas_url(CAS_LOGOUT_PATH))  # 销毁旧 TGT，避免死会话堆积

        captcha = await self._http.get(
            self._cas_url(CAS_NEED_CAPTCHA_PATH), params={"username": self._settings.cas_username}
        )
        try:
            need = captcha.json()["isNeed"]
        except ValueError as e:
            raise NtuContractError("验证码预检响应非 JSON", "验证码预检响应") from e
        if need:
            logger.warning("学校要求验证码，需人工登录恢复会话")
            raise NtuCaptchaRequiredError("学校要求滑块验证码，需人工登录一次恢复会话")

        page = await self._http.get(
            self._cas_url(CAS_LOGIN_PATH), params={"service": MNET_SERVICE_URL}
        )
        lp = cas.parse_login_page(page.text)
        await self._http.post(
            self._cas_url(CAS_BFP_PATH),
            data={"bfp": self._settings.cas_browser_fingerprint},
        )

        logger.info("完整登录：提交凭据")
        form = {
            "username": self._settings.cas_username,
            "password": cas.encrypt_password(self._settings.cas_password, lp.salt),
            "lt": lp.lt,
            "execution": lp.execution,
            "_eventId": "submit",
            "cllt": "userNameLogin",
            "dllt": "generalLogin",  # 桌面主题
        }
        resp = await self._http.post(
            self._cas_url(CAS_LOGIN_PATH),
            params={"service": MNET_SERVICE_URL},
            data=form,
            follow_redirects=True,  # 走完 CAS → ticket 校验 → JSESSIONID 全链
        )
        final = resp.url
        if final.host == _PAY_DOMAIN:
            if not self._has_pay_session():
                logger.warning("完整登录已到达 pay，但未取得 JSESSIONID")
            logger.info("完整登录成功")
            self._save_session()
            return
        if CAS_REAUTH_PAGE in final.path:
            self._mfa_page = cas.parse_mfa_page(resp.text)
            self._save_session()
            logger.warning("完整登录：需要多因子认证")
            raise NtuMfaRequiredError("学校要求多因子认证")
        if final.path == CAS_LOGIN_PATH:
            raise NtuAuthError(cas.extract_error_message(resp.text) or "登录未通过")
        raise NtuContractError(f"登录最终地址异常：{final.path}", "登录最终地址")

    async def send_mfa_sms(self) -> dict[str, Any]:
        """切换到短信方式并发送验证码；返回发码接口响应。"""
        page = self._require_mfa_page()
        if page.re_auth_type != "3":
            change = await self._http.post(
                self._cas_url(CAS_CHANGE_REAUTH_PATH),
                headers=_MFA_HEADERS,
                data={
                    "isMultifactor": page.is_multifactor,
                    "reAuthType": "3",
                    "service": page.service,
                },
            )
            change.raise_for_status()
            result = change.json()
            if str(result.get("code")) != "1":
                raise NtuAuthError("切换到短信验证方式失败")
        resp = await self._http.post(
            self._cas_url(CAS_DYNAMIC_CODE_PATH),
            headers=_MFA_HEADERS,
            data={
                "userName": page.re_auth_user_id,
                "authCodeTypeName": "reAuthDynamicCodeType",
            },
        )
        resp.raise_for_status()
        return resp.json()

    async def submit_mfa_code(self, code: str) -> dict[str, Any]:
        """提交短信验证码并写信任；成功后完成 SSO 到 pay。"""
        page = self._require_mfa_page()
        resp = await self._http.post(
            self._cas_url(CAS_REAUTH_SUBMIT_PATH),
            headers=_MFA_HEADERS,
            data={
                "service": page.service,
                "reAuthType": "3",
                "isMultifactor": page.is_multifactor,
                "password": "",
                "dynamicCode": code,
                "uuid": "",
                "answer1": "",
                "answer2": "",
                "otpCode": "",
                "skipTmpReAuth": "true",
            },
        )
        resp.raise_for_status()
        result = resp.json()
        if result.get("code") != "reAuth_success":
            return result
        logger.info("多因子认证：验证码通过")
        reached_pay = False
        for attempt in range(2):
            try:
                login = await self._http.get(
                    self._cas_url(CAS_LOGIN_PATH),
                    params={"service": page.service},
                    follow_redirects=True,
                )
            except httpx.HTTPError as e:
                logger.warning("多因子认证：SSO 第 %d 次失败（%s）", attempt + 1, e)
            else:
                if login.url.host == _PAY_DOMAIN:
                    reached_pay = True
                    break
                logger.warning(
                    "多因子认证：SSO 第 %d 次最终地址异常（%s）",
                    attempt + 1,
                    login.url.path,
                )
            if attempt == 0:
                await asyncio.sleep(1)
        self._mfa_page = None
        self._mfa_pending = None
        self._save_session()
        if not reached_pay:
            logger.warning("多因子认证：信任已写入，业务会话未建立")
            raise NtuMfaTrustedError("验证码已通过，但业务会话未建立")
        logger.info("多因子认证：业务会话已建立")
        return result

    def _require_mfa_page(self) -> cas.MfaPage:
        if self._mfa_page is None:
            raise NtuAuthError("当前没有待完成的多因子认证会话")
        return self._mfa_page

    @property
    def mfa_page(self) -> cas.MfaPage | None:
        return self._mfa_page

    @property
    def mfa_pending(self) -> dict[str, object] | None:
        return self._mfa_pending

    def set_mfa_pending(self, pending: dict[str, object] | None) -> None:
        self._mfa_pending = pending
        if pending is None:
            self._mfa_page = None
        self._save_session()

    # ---- 会话状态 ----

    def _has_castgc(self) -> bool:
        return any(
            c.name == "CASTGC" and _CASTGC_DOMAIN in (c.domain or "")
            for c in self._http.cookies.jar
        )

    def _has_pay_session(self) -> bool:
        return any(
            c.name == "JSESSIONID" and _PAY_DOMAIN in (c.domain or "")
            for c in self._http.cookies.jar
        )

    # ---- URL ----

    def _cas_url(self, path: str) -> str:
        return self._settings.cas_base_url + path

    def _pay_url(self, path: str) -> str:
        return self._settings.pay_base_url + path
