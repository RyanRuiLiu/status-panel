"""MFA pending 与验证页契约测试。"""

import time
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI

from app.auth.router import router as auth_router
from app.auth.service import (
    CODE_TTL,
    MAX_ATTEMPTS,
    MAX_RESENDS,
    PENDING_TTL,
    RESEND_COOLDOWN,
    MfaError,
    MfaService,
)
from app.integrations.ntu.errors import NtuMfaTrustedError
from tests.fakes import FakeMfaClient, FakePoller


@pytest.fixture
def client() -> FakeMfaClient:
    return FakeMfaClient()


@pytest.fixture
def service(client: FakeMfaClient) -> MfaService:
    return MfaService(client)


async def new_csrf(service: MfaService, token: str) -> str:
    value = service.new_csrf(token)
    assert value is not None
    return value


@pytest.fixture
async def api(
    service: MfaService,
) -> AsyncIterator[tuple[httpx.AsyncClient, FastAPI]]:
    app = FastAPI()
    app.include_router(auth_router)
    app.state.mfa = service
    app.state.poller = FakePoller()
    transport = httpx.ASGITransport(app=app)
    http = httpx.AsyncClient(transport=transport, base_url="http://test", trust_env=False)
    yield http, app
    await http.aclose()


async def test_start_creates_pending_and_token(service, client):
    token = await service.start()
    assert len(token) == 43
    assert client.send_calls == 1
    pending = service.get(token)
    assert pending is not None
    assert pending.token_hash != token
    assert pending.csrf_hash == ""
    assert client.mfa_page is not None
    assert pending.service == client.mfa_page.service


async def test_start_without_page_raises():
    service = MfaService(FakeMfaClient(with_page=False))
    with pytest.raises(MfaError):
        await service.start()


async def test_start_send_failure_raises(service, client):
    client.send_result = {"res": "fail", "returnMessage": "验证码发送失败"}
    with pytest.raises(MfaError, match="验证码发送失败"):
        await service.start()


async def test_csrf_rotation(service):
    token = await service.start()
    first = await new_csrf(service, token)
    assert service.verify_csrf(token, first)
    second = await new_csrf(service, token)
    assert second is not None
    assert not service.verify_csrf(token, first)
    assert service.verify_csrf(token, second)


async def test_pending_expires(service, client):
    token = await service.start()
    pending = service.get(token)
    assert pending is not None
    pending.created_at = time.time() - PENDING_TTL - 1
    assert service.current() is None
    assert client.pending is None


async def test_submit_invalid_token(service):
    result = await service.submit("bad-token", "123456", "csrf")
    assert result.status == 404


async def test_submit_invalid_csrf(service):
    token = await service.start()
    result = await service.submit(token, "123456", "bad-csrf")
    assert result.status == 403


async def test_submit_invalid_code_format(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    result = await service.submit(token, "abc", csrf)
    assert result.status == 400
    assert client.submit_calls == []


async def test_submit_code_expired(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    pending = service.get(token)
    assert pending is not None
    pending.code_sent_at = time.time() - CODE_TTL - 1
    result = await service.submit(token, "123456", csrf)
    assert result.status == 410
    assert client.submit_calls == []
    assert service.get(token) is not None


async def test_submit_wrong_code_counts_and_clears_at_limit(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_result = {"code": "reAuth_failed", "message": "验证码错误"}
    for _ in range(MAX_ATTEMPTS):
        result = await service.submit(token, "000000", csrf)
        assert result.status == 400
    pending = service.get(token)
    assert pending is not None
    assert pending.attempts == MAX_ATTEMPTS
    result = await service.submit(token, "000000", csrf)
    assert result.status == 429
    assert service.get(token) is None
    assert len(client.submit_calls) == MAX_ATTEMPTS


async def test_submit_session_expired_clears_pending(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_result = {"code": "reAuth_redirect", "errCode": "206302", "success": False}
    result = await service.submit(token, "123456", csrf)
    assert result.status == 410
    assert service.get(token) is None
    assert client.pending is None


async def test_submit_success_clears_pending(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    result = await service.submit(token, "123456", csrf)
    assert result.ok
    assert service.get(token) is None
    assert client.pending is None
    assert client.mfa_page is None


async def test_submit_school_failure_keeps_pending(service, client):
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_result = {"code": "reAuth_failed"}
    pending = service.get(token)
    assert pending is not None
    pending.attempts = MAX_ATTEMPTS - 1
    result = await service.submit(token, "123456", csrf)
    assert result.status == 400
    assert service.get(token) is not None


async def test_resend_cooldown_and_limit(service, client):
    token = await service.start()
    assert await service.resend(token) is None  # 120 秒冷却内
    assert client.send_calls == 1

    pending = service.get(token)
    assert pending is not None
    for expected in (1, 2, 3):
        pending.last_sent_at = time.time() - RESEND_COOLDOWN - 1
        assert await service.resend(token) is not None
        assert pending.resends == expected

    pending.last_sent_at = time.time() - RESEND_COOLDOWN - 1
    assert await service.resend(token) is None
    assert service.get(token) is None


async def test_auto_resend_rotates_token_after_restart(client):
    first = MfaService(client)
    old_token = await first.start()
    second = MfaService(client)
    pending = second.current()
    assert pending is not None
    pending.code_sent_at = time.time() - CODE_TTL - 1

    new_token = await second.auto_resend()

    assert new_token is not None
    assert new_token != old_token
    assert second.get(new_token) is not None
    assert second.get(old_token) is None
    assert client.send_calls == 2
    assert pending.resends == 1


async def test_auto_resend_limit_clears_pending(service, client):
    token = await service.start()
    pending = service.get(token)
    assert pending is not None
    pending.code_sent_at = time.time() - CODE_TTL - 1
    pending.resends = MAX_RESENDS
    assert await service.auto_resend() is None
    assert service.get(token) is None


async def test_router_get_verify_page(service, api):
    http, _ = api
    token = await service.start()
    response = await http.get("/api/v1/auth/verify", params={"token": token})
    assert response.status_code == 200
    assert 'name="code"' in response.text
    assert 'name="csrf_token"' in response.text
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"


async def test_router_get_invalid_token(service, api):
    http, _ = api
    response = await http.get("/api/v1/auth/verify", params={"token": "bad"})
    assert "链接已失效，请等待新的验证信息" in response.text


async def test_router_post_success_queries(service, api):
    http, app = api
    token = await service.start()
    csrf = await new_csrf(service, token)
    response = await http.post(
        "/api/v1/auth/verify",
        params={"token": token},
        data={"code": "123456", "csrf_token": csrf},
    )
    assert "验证成功" in response.text
    assert app.state.poller.calls == 1
    assert service.get(token) is None


async def test_router_post_wrong_code(service, client, api):
    http, app = api
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_result = {"code": "reAuth_failed"}
    response = await http.post(
        "/api/v1/auth/verify",
        params={"token": token},
        data={"code": "000000", "csrf_token": csrf},
    )
    assert "验证码错误或已过期" in response.text
    assert app.state.poller.calls == 0
    assert service.get(token) is not None


async def test_router_post_invalid_csrf(service, api):
    http, _ = api
    token = await service.start()
    response = await http.post(
        "/api/v1/auth/verify",
        params={"token": token},
        data={"code": "123456", "csrf_token": "bad"},
    )
    assert "页面已失效，请刷新后重试" in response.text


async def test_router_resend_cooldown_then_success(service, api):
    http, _ = api
    token = await service.start()
    csrf = await new_csrf(service, token)

    first = await http.post(
        "/api/v1/auth/verify/resend",
        params={"token": token},
        data={"csrf_token": csrf},
    )
    assert "暂时无法重发，请稍后重试" in first.text

    csrf = await new_csrf(service, token)
    pending = service.get(token)
    assert pending is not None
    pending.last_sent_at = time.time() - RESEND_COOLDOWN - 1
    second = await http.post(
        "/api/v1/auth/verify/resend",
        params={"token": token},
        data={"csrf_token": csrf},
    )
    assert "新验证码已发送" in second.text


async def test_router_resend_limit_invalidates(service, api):
    http, _ = api
    token = await service.start()
    csrf = await new_csrf(service, token)
    pending = service.get(token)
    assert pending is not None
    pending.last_sent_at = time.time() - RESEND_COOLDOWN - 1
    pending.resends = MAX_RESENDS

    response = await http.post(
        "/api/v1/auth/verify/resend",
        params={"token": token},
        data={"csrf_token": csrf},
    )
    assert "链接已失效，请等待新的验证信息" in response.text
    assert service.get(token) is None


async def test_router_poll_failure_keeps_success_page(service, api):
    http, app = api
    app.state.poller = FakePoller(error=RuntimeError("查询失败"))
    token = await service.start()
    csrf = await new_csrf(service, token)
    response = await http.post(
        "/api/v1/auth/verify",
        params={"token": token},
        data={"code": "123456", "csrf_token": csrf},
    )
    assert response.status_code == 200
    assert "验证成功" in response.text


async def test_submit_trusted_but_no_pay_returns_success(service, client):
    """信任已写入但 pay 会话未建立：按验证成功处理并清除 pending。"""
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_error = NtuMfaTrustedError("验证码已通过，但业务会话未建立")

    result = await service.submit(token, "123456", csrf)

    assert result.ok
    assert service.get(token) is None
    assert client.pending is None
    assert client.mfa_page is None


async def test_router_post_trusted_no_pay_still_queries(service, client, api):
    """信任已写入但 pay 未建立：页面成功，并立即触发一次轮询恢复。"""
    http, app = api
    token = await service.start()
    csrf = await new_csrf(service, token)
    client.submit_error = NtuMfaTrustedError("验证码已通过，但业务会话未建立")

    response = await http.post(
        "/api/v1/auth/verify",
        params={"token": token},
        data={"code": "123456", "csrf_token": csrf},
    )

    assert "验证成功" in response.text
    assert app.state.poller.calls == 1
    assert service.get(token) is None
