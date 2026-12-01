# pyright: reportPrivateUsage=false
"""电费客户端契约测试（respx 全链路 mock）"""

import json
from pathlib import Path

import httpx
import pytest
import respx
from httpx import Response
from tenacity import wait_none

from app.config import Settings
from app.integrations.ntu import cas
from app.integrations.ntu import payment as payment_module
from app.integrations.ntu.errors import (
    NtuCaptchaRequiredError,
    NtuCheckoutError,
    NtuContractError,
    NtuMfaRequiredError,
    NtuMfaTrustedError,
    NtuNetworkError,
    NtuQueryError,
    NtuSessionError,
)
from app.integrations.ntu.payment import (
    CAS_BFP_PATH,
    CAS_CHANGE_REAUTH_PATH,
    CAS_DYNAMIC_CODE_PATH,
    CAS_LOGIN_PATH,
    CAS_LOGOUT_PATH,
    CAS_NEED_CAPTCHA_PATH,
    CAS_REAUTH_PAGE,
    CAS_REAUTH_SUBMIT_PATH,
    DESKTOP_UA,
    MNET_QUERY_PATH,
    NtuPaymentClient,
)
from app.integrations.ntu.schemas import RoomRef

CAS = "https://authserver.ntu.edu.cn"
PAY = "https://pay.ntu.edu.cn"
QUERY_URL = PAY + MNET_QUERY_PATH
ROOM = RoomRef(xiaoqu_id=2, loudong_id=28, room_id=28017)
SUCCESS_BODY = '{"balance": 45.2, "returncode": "SUCCESS", "returnmsg": "ok"}'
LOGIN_PAGE = (Path(__file__).parent / "fixtures" / "cas_login.html").read_text(encoding="utf-8")
MFA_PATH = "/authserver/reAuthCheck/" + CAS_REAUTH_PAGE
MFA_PAGE = """
<html><body>
<script>
var reAuthParams = {
    "service": "http:\\/\\/pay.ntu.edu.cn\\/MNetWorkUI\\/signAuthentication",
    "reAuthUserId": "tester",
    "reAuthType": "8",
    "isMultifactor": "true",
    "isSleepAccount": "0",
    "ipAnomaly": "0"
};
</script>
</body></html>
"""


def make_client(
    min_login_interval: float = 0.0, session_path: Path | None = None
) -> NtuPaymentClient:
    http = httpx.AsyncClient(headers={"User-Agent": DESKTOP_UA}, trust_env=False)
    settings = Settings(
        cas_username="tester",
        cas_password="secret",
        cas_browser_fingerprint="A" * 32,
        ntu_xiaoqu_id=2,
        ntu_loudong_id=28,
        ntu_room_id=28017,
        shower_base_url="https://shower.test",
        shower_device_id="dev-1",
    )
    return NtuPaymentClient(
        http,
        settings,
        min_login_interval=min_login_interval,
        retry_wait=wait_none(),
        session_path=session_path,
    )


def expired() -> Response:
    return Response(302, headers={"Location": PAY + "/MNetWorkUI/slogin.html"})


def mock_ticket_chain(castgc: str | None):
    """ticket 校验链：signAuthentication 签发 JSESSIONID → 落地 showPublic。"""
    headers = {
        "Set-Cookie": f"JSESSIONID=js-{castgc or 'x'}; Path=/MNetWorkUI",
        "Location": PAY + "/MNetWorkUI/showPublic",
    }
    respx.get(PAY + "/MNetWorkUI/signAuthentication").mock(
        return_value=Response(302, headers=headers)
    )
    respx.get(PAY + "/MNetWorkUI/showPublic").mock(return_value=Response(200, text="ok"))


def mock_full_login(castgc: str) -> respx.Route:
    """完整登录链：logout → 验证码预检 → 登录页 → 表单提交（签发 CASTGC）→ ticket 链。"""
    respx.get(CAS + CAS_LOGOUT_PATH).mock(return_value=Response(200, text="注销成功"))
    respx.get(CAS + CAS_NEED_CAPTCHA_PATH).mock(
        return_value=Response(200, text='{"isNeed": false}')
    )
    respx.get(CAS + CAS_LOGIN_PATH).mock(return_value=Response(200, text=LOGIN_PAGE))
    respx.post(CAS + CAS_BFP_PATH).mock(return_value=Response(200, text="{}"))
    mock_ticket_chain(castgc)
    return respx.post(CAS + CAS_LOGIN_PATH).mock(
        return_value=Response(
            302,
            headers={
                "Set-Cookie": f"CASTGC={castgc}; Path=/authserver; Domain=authserver.ntu.edu.cn",
                "Location": PAY + "/MNetWorkUI/signAuthentication?ticket=ST-1",
            },
        )
    )


def mock_full_login_mfa(castgc: str = "TGT-mfa") -> respx.Route:
    """完整登录链：密码通过后停在 MFA 页，并携带 reAuthParams。"""
    respx.get(CAS + CAS_LOGOUT_PATH).mock(return_value=Response(200, text="注销成功"))
    respx.get(CAS + CAS_NEED_CAPTCHA_PATH).mock(
        return_value=Response(200, text='{"isNeed": false}')
    )
    respx.get(CAS + CAS_LOGIN_PATH).mock(return_value=Response(200, text=LOGIN_PAGE))
    respx.post(CAS + CAS_BFP_PATH).mock(return_value=Response(200, text="{}"))
    respx.post(CAS + CAS_LOGIN_PATH).mock(
        return_value=Response(
            302,
            headers={
                "Set-Cookie": f"CASTGC={castgc}; Path=/authserver; Domain=authserver.ntu.edu.cn",
                "Location": CAS + MFA_PATH,
            },
        )
    )
    return respx.get(CAS + MFA_PATH).mock(return_value=Response(200, text=MFA_PAGE))


@respx.mock
async def test_get_balance_success():
    c = make_client()
    query = respx.post(QUERY_URL).mock(return_value=Response(200, text=SUCCESS_BODY))
    assert await c.get_balance(ROOM) == 45.2
    # 契约：查询体（sign 由校区 id 映射）
    body = query.calls.last.request.content.decode()
    assert "sign=zhuxiaoqu" in body  # xiaoqu_id=2 → zhuxiaoqu
    assert "factorycode=E017" in body
    assert "room_id=28017" in body


@respx.mock
async def test_campus_sign_mapping():
    """sign 随校区 id 映射（qidong/zhuxiaoqu/qixiu，学校页面源码）。"""
    c = make_client()
    query = respx.post(QUERY_URL).mock(return_value=Response(200, text=SUCCESS_BODY))
    await c.get_balance(RoomRef(xiaoqu_id=1, loudong_id=1, room_id=1))
    assert "sign=qidong" in query.calls.last.request.content.decode()


@respx.mock
async def test_expired_then_light_renew():
    """有 CASTGC：会话过期 → 轻续期（CAS 直接签 ST，零登录记录）→ 重试成功。"""
    c = make_client()
    c._http.cookies.set("CASTGC", "TGT-live", domain="authserver.ntu.edu.cn")
    respx.post(QUERY_URL).mock(side_effect=[expired(), Response(200, text=SUCCESS_BODY)])
    respx.get(CAS + CAS_LOGIN_PATH).mock(
        return_value=Response(
            302, headers={"Location": PAY + "/MNetWorkUI/signAuthentication?ticket=ST-1"}
        )
    )
    mock_ticket_chain("TGT-live")
    assert await c.get_balance(ROOM) == 45.2


@respx.mock
async def test_expired_then_full_login():
    """无 CASTGC：会话过期 → 完整登录（logout → 验证码预检 → 表单提交）→ 重试成功。"""
    c = make_client()
    respx.post(QUERY_URL).mock(side_effect=[expired(), Response(200, text=SUCCESS_BODY)])
    login_post = mock_full_login("TGT-new")

    assert await c.get_balance(ROOM) == 45.2

    # 契约：表单字段
    body = login_post.calls.last.request.content.decode()
    assert "username=tester" in body
    assert "password=" in body  # 密文字段
    assert "cllt=userNameLogin" in body
    assert "dllt=generalLogin" in body
    assert "rmShown" not in body  # PC 主题字段，手机版不存在
    assert "userPassword" not in body  # 原文密码字段被禁用，不提交


@respx.mock
async def test_light_renew_fail_falls_to_full_login():
    """CASTGC 已死：轻续期落回登录页（拿不到 JSESSIONID）→ 完整登录。"""
    c = make_client()
    c._http.cookies.set("CASTGC", "TGT-dead", domain="authserver.ntu.edu.cn")
    respx.post(QUERY_URL).mock(side_effect=[expired(), Response(200, text=SUCCESS_BODY)])
    respx.get(CAS + CAS_LOGIN_PATH).mock(
        return_value=Response(200, text=LOGIN_PAGE)
    )  # 轻续期落回登录页
    mock_full_login("TGT-fresh")
    assert await c.get_balance(ROOM) == 45.2


@respx.mock
async def test_captcha_required():
    """checkNeedCaptcha 返回 isNeed=true → 软失败（滑块无法程序化通过）。"""
    c = make_client()
    respx.post(QUERY_URL).mock(return_value=expired())
    respx.get(CAS + CAS_NEED_CAPTCHA_PATH).mock(return_value=Response(200, text='{"isNeed": true}'))
    with pytest.raises(NtuCaptchaRequiredError):
        await c.get_balance(ROOM)


@respx.mock
async def test_checkout_period():
    """结账期：302 → pages/error/accounting.jsp（生产日志实证，2026-11-01/02 共 12 例）。"""
    c = make_client()
    respx.post(QUERY_URL).mock(
        return_value=Response(
            302,
            headers={"Location": PAY + "/MNetWorkUI/school/ntdx/pages/error/accounting.jsp"},
        )
    )
    with pytest.raises(NtuCheckoutError):
        await c.get_balance(ROOM)


@respx.mock
async def test_unknown_redirect_is_contract_breach():
    """302 去向既非 slogin 也非结账页 = 未观测状态 → NtuContractError 显式炸出。"""
    c = make_client()
    respx.post(QUERY_URL).mock(
        return_value=Response(302, headers={"Location": PAY + "/MNetWorkUI/somewhere_new.html"})
    )
    with pytest.raises(NtuContractError):
        await c.get_balance(ROOM)


@respx.mock
async def test_business_error():
    c = make_client()
    respx.post(QUERY_URL).mock(
        return_value=Response(
            200, text='{"balance": null, "returncode": "ERROR", "returnmsg": "连接超时"}'
        )
    )
    with pytest.raises(NtuQueryError):
        await c.get_balance(ROOM)


@respx.mock
async def test_transient_error_retried():
    """通用有界重试：前两次业务失败、第三次成功 → 整体成功（3 次调用）。"""
    c = make_client()
    route = respx.post(QUERY_URL).mock(
        side_effect=[
            Response(200, text='{"balance": null, "returncode": "ERROR", "returnmsg": "连接超时"}'),
            Response(200, text='{"balance": null, "returncode": "ERROR", "returnmsg": "连接超时"}'),
            Response(200, text=SUCCESS_BODY),
        ]
    )
    assert await c.get_balance(ROOM) == 45.2
    assert route.calls.call_count == 3


@respx.mock
async def test_retry_exhausted():
    """重试耗尽后抛出最后一次的错误（3 次尝试）。"""
    c = make_client()
    route = respx.post(QUERY_URL).mock(
        return_value=Response(
            200, text='{"balance": null, "returncode": "ERROR", "returnmsg": "连接超时"}'
        )
    )
    with pytest.raises(NtuQueryError):
        await c.get_balance(ROOM)
    assert route.calls.call_count == 3


@respx.mock
async def test_full_login_throttled():
    """登录次数纪律：节流窗口内拒绝第二次完整登录。"""
    c = make_client(min_login_interval=600)
    mock_full_login("TGT-1")

    await c._full_login()  # 第一次：成功
    with pytest.raises(NtuSessionError):
        await c._full_login()  # 节流窗口内：拒绝


@respx.mock
async def test_transport_error_translated():
    """网络层失败（连接拒绝/超时等 httpx.HTTPError 全族）统一翻译为 NtuNetworkError。"""
    c = make_client()
    respx.post(QUERY_URL).mock(side_effect=httpx.ConnectError("connection refused"))
    with pytest.raises(NtuNetworkError):
        await c.get_balance(ROOM)


@respx.mock
async def test_needcaptcha_contract_breach():
    """验证码预检响应非 JSON = 响应不符合契约 → NtuContractError（不裸抛 ValueError）。"""
    c = make_client()
    respx.post(QUERY_URL).mock(return_value=expired())
    respx.get(CAS + CAS_NEED_CAPTCHA_PATH).mock(
        return_value=Response(200, text="<html>维护中</html>")
    )
    with pytest.raises(NtuContractError):
        await c.get_balance(ROOM)


@respx.mock
async def test_session_persisted_after_full_login(tmp_path):
    """登录次数纪律：完整登录的 cookie 落盘，供下次启动恢复。"""
    path = tmp_path / "session.json"
    c = make_client(session_path=path)
    mock_full_login("TGT-1")
    await c._full_login()
    assert path.exists()


@respx.mock
async def test_session_restored_on_restart(tmp_path):
    """重启后从磁盘恢复会话：CASTGC 与 JSESSIONID 均在，首轮轮询免完整登录。"""
    path = tmp_path / "session.json"
    first = make_client(session_path=path)
    mock_full_login("TGT-1")
    await first._full_login()

    second = make_client(session_path=path)
    assert second._has_castgc()
    assert second._has_pay_session()


async def test_session_load_ignores_corrupt_file(tmp_path):
    """会话文件损坏 = 静默跳过（不抛错），后续走完整登录。"""
    path = tmp_path / "session.json"
    path.write_text("not-json", encoding="utf-8")
    c = make_client(session_path=path)
    assert not c._has_castgc()


async def test_session_load_skips_expired_cookies(tmp_path):
    """过期的持久化 cookie 恢复时跳过。"""
    path = tmp_path / "session.json"
    path.write_text(
        '[{"name": "CASTGC", "value": "stale", "domain": "authserver.ntu.edu.cn",'
        ' "path": "/", "expires": 0}]',
        encoding="utf-8",
    )
    c = make_client(session_path=path)
    assert not c._has_castgc()


@respx.mock
async def test_light_renew_ignores_stale_pay_cookie():
    """旧业务 cookie 仍在时，CAS 拒绝续期不得判成功。"""
    c = make_client()
    c._http.cookies.set("CASTGC", "TGT-dead", domain="authserver.ntu.edu.cn")
    c._http.cookies.set("JSESSIONID", "stale", domain="pay.ntu.edu.cn", path="/MNetWorkUI")
    respx.post(QUERY_URL).mock(side_effect=[expired(), Response(200, text=SUCCESS_BODY)])
    respx.get(CAS + CAS_LOGIN_PATH).mock(return_value=Response(200, text=LOGIN_PAGE))
    mock_full_login("TGT-fresh")
    assert await c.get_balance(ROOM) == 45.2


@respx.mock
async def test_full_login_mfa_required():
    """密码后最终 URL 为多因子认证页：以专用异常中止，不得按 CASTGC 判成功。"""
    c = make_client()
    mock_full_login_mfa()
    with pytest.raises(NtuMfaRequiredError):
        await c._full_login()
    assert c.mfa_page is not None
    assert c.mfa_page.re_auth_user_id == "tester"
    assert c.mfa_page.service.startswith("http://pay.ntu.edu.cn/")


@respx.mock
async def test_full_login_mfa_page_persisted_and_restored(tmp_path):
    """MFA 页参数随会话文件持久化，重启后可直接发码与提交。"""
    path = tmp_path / "session.json"
    first = make_client(session_path=path)
    mock_full_login_mfa()
    with pytest.raises(NtuMfaRequiredError):
        await first._full_login()

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mfa_page"]["re_auth_user_id"] == "tester"

    second = make_client(session_path=path)
    assert second.mfa_page is not None
    assert second.mfa_page.re_auth_type == "8"


async def test_session_load_ignores_invalid_mfa_page(tmp_path):
    """MFA 页参数字段缺失时不恢复，后续走完整登录。"""
    path = tmp_path / "session.json"
    path.write_text('{"cookies": [], "mfa_page": {"service": "x"}}', encoding="utf-8")
    c = make_client(session_path=path)
    assert c.mfa_page is None


@respx.mock
async def test_send_mfa_sms_switches_type_and_sends():
    """默认微信扫码时先切到短信 3，再调用发码接口。"""
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    change = respx.post(CAS + CAS_CHANGE_REAUTH_PATH).mock(
        return_value=Response(200, json={"code": 1})
    )
    send = respx.post(CAS + CAS_DYNAMIC_CODE_PATH).mock(
        return_value=Response(
            200, json={"res": "success", "mobile": "138****0000", "codeTime": 120}
        )
    )

    result = await c.send_mfa_sms()

    assert result["res"] == "success"
    assert "reAuthType=3" in change.calls.last.request.content.decode()
    body = send.calls.last.request.content.decode()
    assert "userName=tester" in body
    assert "authCodeTypeName=reAuthDynamicCodeType" in body


@respx.mock
async def test_send_mfa_sms_skips_type_change_when_already_sms():
    """MFA 页已是短信类型时不再调用切换接口。"""
    c = make_client()
    c._mfa_page = cas.MfaPage(
        service="http://pay.ntu.edu.cn/MNetWorkUI/signAuthentication",
        re_auth_user_id="tester",
        re_auth_type="3",
        is_multifactor="true",
        is_sleep_account="0",
        ip_anomaly="0",
    )
    send = respx.post(CAS + CAS_DYNAMIC_CODE_PATH).mock(
        return_value=Response(200, json={"res": "success"})
    )

    await c.send_mfa_sms()

    assert send.calls.call_count == 1


@respx.mock
async def test_submit_mfa_code_trusts_and_follows_sso():
    """同一次 MFA 提交写信任，跟随 SSO 到 pay，并清除 MFA 状态。"""
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    submit = respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(200, json={"code": "reAuth_success"})
    )
    respx.get(CAS + CAS_LOGIN_PATH).mock(
        return_value=Response(
            302,
            headers={
                "Set-Cookie": "JSESSIONID=js-1; Path=/MNetWorkUI; Domain=pay.ntu.edu.cn",
                "Location": PAY + "/MNetWorkUI/signAuthentication?ticket=ST-1",
            },
        )
    )
    respx.get(PAY + "/MNetWorkUI/signAuthentication").mock(
        return_value=Response(
            302,
            headers={
                "Set-Cookie": "JSESSIONID=js-1; Path=/MNetWorkUI; Domain=pay.ntu.edu.cn",
                "Location": PAY + "/MNetWorkUI/showPublic",
            },
        )
    )
    respx.get(PAY + "/MNetWorkUI/showPublic").mock(return_value=Response(200, text="ok"))

    result = await c.submit_mfa_code("123456")

    assert result["code"] == "reAuth_success"
    body = submit.calls.last.request.content.decode()
    assert "reAuthType=3" in body
    assert "dynamicCode=123456" in body
    assert "skipTmpReAuth=true" in body
    assert c.mfa_page is None
    assert c.mfa_pending is None
    assert c._has_pay_session()


@respx.mock
async def test_submit_mfa_code_returns_failure_result():
    """学校返回错误码时原样交给服务层，不跟随 SSO。"""
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(200, json={"code": "reAuth_failed", "message": "验证码错误"})
    )

    result = await c.submit_mfa_code("000000")

    assert result["code"] == "reAuth_failed"
    assert c.mfa_page is not None


@respx.mock
async def test_submit_mfa_code_returns_session_expired_result():
    """MFA 会话失效（errCode）时原样返回，由服务层作废 pending。"""
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(
            200, json={"code": "reAuth_redirect", "errCode": "206302", "success": False}
        )
    )

    result = await c.submit_mfa_code("123456")

    assert result["errCode"] == "206302"
    assert c.mfa_page is not None


async def _no_sleep(_: float) -> None:
    return None


@respx.mock
async def test_submit_mfa_code_trusted_but_sso_failure(monkeypatch):
    """验证码已通过写信任，但两次 SSO 都未到 pay：抛专用异常并清理 MFA 状态。"""
    monkeypatch.setattr(payment_module.asyncio, "sleep", _no_sleep)
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(200, json={"code": "reAuth_success"})
    )
    route = respx.get(CAS + CAS_LOGIN_PATH).mock(return_value=Response(200, text=LOGIN_PAGE))

    with pytest.raises(NtuMfaTrustedError):
        await c.submit_mfa_code("123456")

    assert route.calls.call_count == 2
    assert c.mfa_page is None
    assert c.mfa_pending is None


@respx.mock
async def test_submit_mfa_code_trusted_sso_retry_succeeds(monkeypatch):
    """第一次 SSO 未到 pay，重试一次到达 pay：正常成功。"""
    monkeypatch.setattr(payment_module.asyncio, "sleep", _no_sleep)
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(200, json={"code": "reAuth_success"})
    )
    mock_ticket_chain("TGT-mfa")
    route = respx.get(CAS + CAS_LOGIN_PATH).mock(
        side_effect=[
            Response(200, text=LOGIN_PAGE),
            Response(
                302,
                headers={"Location": PAY + "/MNetWorkUI/signAuthentication?ticket=ST-1"},
            ),
        ]
    )

    result = await c.submit_mfa_code("123456")

    assert result["code"] == "reAuth_success"
    assert route.calls.call_count == 2
    assert c.mfa_page is None
    assert c._has_pay_session()


@respx.mock
async def test_submit_mfa_code_trusted_sso_network_error(monkeypatch):
    """写信任后两次 SSO 网络失败：抛专用异常并清理 MFA 状态。"""
    monkeypatch.setattr(payment_module.asyncio, "sleep", _no_sleep)
    c = make_client()
    c._mfa_page = cas.parse_mfa_page(MFA_PAGE)
    respx.post(CAS + CAS_REAUTH_SUBMIT_PATH).mock(
        return_value=Response(200, json={"code": "reAuth_success"})
    )
    route = respx.get(CAS + CAS_LOGIN_PATH).mock(side_effect=httpx.ConnectError("x"))

    with pytest.raises(NtuMfaTrustedError):
        await c.submit_mfa_code("123456")

    assert route.calls.call_count == 2
    assert c.mfa_page is None
    assert c.mfa_pending is None


@respx.mock
async def test_full_login_uses_fingerprint():
    """完整登录前写入指纹；表单使用桌面主题与 Firefox UA。"""
    c = make_client()
    login = mock_full_login("TGT-1")
    await c._full_login()
    fingerprint = c._settings.cas_browser_fingerprint
    bfp_calls = [call for call in respx.calls if call.request.url.path == CAS_BFP_PATH]
    assert bfp_calls
    assert bfp_calls[-1].request.content == b"bfp=" + fingerprint.encode()
    assert login.calls.last.request.headers["user-agent"] == DESKTOP_UA
    assert "dllt=generalLogin" in login.calls.last.request.content.decode()
    assert c._http.cookies.get("MULTIFACTOR_BROWSER_FINGERPRINT") == fingerprint
