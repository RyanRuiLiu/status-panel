"""MFA 验证页面与重发端点。"""

import html
import logging
from pathlib import Path
from string import Template
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.auth.service import MfaService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

_TEMPLATE = Template((Path(__file__).parent / "verify.html").read_text(encoding="utf-8"))

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
}


def _service(request: Request) -> MfaService:
    return request.app.state.mfa


def _page(
    *,
    token: str,
    csrf: str,
    message: str = "",
    show_form: bool = True,
    show_resend: bool = False,
    code_value: str = "",
) -> HTMLResponse:
    body = _TEMPLATE.substitute(
        token=token,
        csrf_token=csrf,
        message=message,
        form_display="block" if show_form else "none",
        resend_display="block" if show_resend else "none",
        code_value=code_value,
    )
    return HTMLResponse(body, headers=_HEADERS)


async def _form_fields(request: Request) -> dict[str, str]:
    """读取 URL 编码表单；页面提交验证码与 CSRF，无需额外依赖。"""
    try:
        text = (await request.body()).decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return {key: values[0] for key, values in parse_qs(text, keep_blank_values=True).items()}


async def _query_after_verify(request: Request) -> None:
    """验证成功后立即复用现有轮询查询并写入采样；失败时由下一轮轮询自动恢复。"""
    poller = getattr(request.app.state, "poller", None)
    if poller is None:
        return
    try:
        await poller.poll_once()
    except Exception:
        logger.exception("验证成功后立即查询失败")


@router.get("/verify", response_class=HTMLResponse)
async def verify_page(request: Request, token: str) -> HTMLResponse:
    service = _service(request)
    pending = service.get(token)
    if pending is None:
        logger.info("验证页链接无效或已过期")
        return _page(
            token=token, csrf="", message="链接已失效，请等待新的验证信息", show_form=False
        )
    if service.code_expired(pending):
        return _page(
            token=token,
            csrf=service.new_csrf(token) or "",
            message="验证码已过期，请重新发送",
            show_resend=True,
        )
    csrf = service.new_csrf(token) or ""
    return _page(token=token, csrf=csrf)


@router.post("/verify", response_class=HTMLResponse)
async def verify_submit(request: Request, token: str) -> HTMLResponse:
    service = _service(request)
    form = await _form_fields(request)
    code = form.get("code", "").strip()
    csrf = form.get("csrf_token", "")
    result = await service.submit(token, code, csrf)
    if result.ok:
        await _query_after_verify(request)
        return _page(token=token, csrf="", message=result.message, show_form=False)
    pending = service.get(token)
    if pending is None:
        return _page(token=token, csrf="", message=result.message, show_form=False)
    return _page(
        token=token,
        csrf=service.new_csrf(token) or "",
        message=result.message,
        show_resend=result.status in (410, 502),
        code_value=html.escape(code),
    )


@router.post("/verify/resend", response_class=HTMLResponse)
async def verify_resend(request: Request, token: str) -> HTMLResponse:
    service = _service(request)
    form = await _form_fields(request)
    csrf = form.get("csrf_token", "")
    if not service.verify_csrf(token, csrf):
        if service.get(token) is None:
            return _page(
                token=token,
                csrf="",
                message="链接已失效，请等待新的验证信息",
                show_form=False,
            )
        return _page(
            token=token,
            csrf=service.new_csrf(token) or "",
            message="页面已失效，请刷新后重试",
        )
    resent = await service.resend(token)
    if service.get(token) is None:
        return _page(
            token=token,
            csrf="",
            message="链接已失效，请等待新的验证信息",
            show_form=False,
        )
    if resent is None:
        return _page(
            token=token,
            csrf=service.new_csrf(token) or "",
            message="暂时无法重发，请稍后重试",
            show_resend=True,
        )
    return _page(
        token=token,
        csrf=service.new_csrf(token) or "",
        message="新验证码已发送",
        show_resend=True,
    )
