"""共享测试替身。"""

from typing import Any

from app.integrations.ntu.cas import MfaPage
from app.integrations.ntu.schemas import RoomRef


class FakeNtuClient:
    """BalanceClient 协议测试替身：按队列吐余额结果。"""

    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls: list[RoomRef] = []

    async def get_balance(self, room: RoomRef) -> float:
        self.calls.append(room)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeMfa:
    """MfaCoordinator 测试替身：记录调用并按配置返回 token 或抛错。"""

    def __init__(
        self,
        token: str = "page-token",
        auto_token: str | None = None,
        start_error: Exception | None = None,
    ):
        self.token = token
        self.auto_token = token if auto_token is None else auto_token
        self.start_error = start_error
        self.pending: object | None = None
        self.started = 0
        self.auto_resends = 0

    def current(self) -> object | None:
        return self.pending

    async def start(self) -> str:
        self.started += 1
        if self.start_error is not None:
            raise self.start_error
        self.pending = object()
        return self.token

    async def auto_resend(self) -> str | None:
        self.auto_resends += 1
        return self.auto_token if self.pending is not None else None

    def clear(self) -> None:
        self.pending = None


class FakeMfaClient:
    """MfaClient 测试替身：记录发码与提交，返回可配置响应。"""

    def __init__(self, page: MfaPage | None = None, *, with_page: bool = True):
        self._page = page if page is not None else (default_mfa_page() if with_page else None)
        self.pending: dict[str, object] | None = None
        self.send_result: dict[str, Any] = {"res": "success"}
        self.submit_result: dict[str, Any] = {"code": "reAuth_success"}
        self.submit_error: Exception | None = None
        self.send_calls = 0
        self.submit_calls: list[str] = []

    @property
    def mfa_page(self) -> MfaPage | None:
        return self._page

    @property
    def mfa_pending(self) -> dict[str, object] | None:
        return self.pending

    async def send_mfa_sms(self) -> dict[str, Any]:
        self.send_calls += 1
        return self.send_result

    async def submit_mfa_code(self, code: str) -> dict[str, Any]:
        self.submit_calls.append(code)
        if self.submit_error is not None:
            raise self.submit_error
        return self.submit_result

    def set_mfa_pending(self, pending: dict[str, object] | None) -> None:
        self.pending = pending
        if pending is None:
            self._page = None


class FakePoller:
    """验证成功后的立即查询替身。"""

    def __init__(self, error: Exception | None = None):
        self.calls = 0
        self._error = error

    async def poll_once(self) -> None:
        self.calls += 1
        if self._error is not None:
            raise self._error


def default_mfa_page() -> MfaPage:
    return MfaPage(
        service="http://pay.ntu.edu.cn/MNetWorkUI/signAuthentication",
        re_auth_user_id="tester",
        re_auth_type="8",
        is_multifactor="true",
        is_sleep_account="0",
        ip_anomaly="0",
    )
